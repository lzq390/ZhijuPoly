"""Disposable gateway and offline Instruct worker, scoped to one fresh rehearsal."""
from contextlib import contextmanager
from hashlib import sha256
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import time
from uuid import uuid4

from station import IMAGE, ROOT, manager, run, wait_until
from openscience_m2_dev import API_IMAGE, instruct_gpu_options, local_model_placement

GATEWAY = "sha256:6b6257257ed4c31a879ad2f525c288fc423121aeef55340da0825174a2338d1f"
RESEARCH = "b205871ffcda34bff41a932aa4958dd386a52d93e294b3615d279829a71d2ec6"
LABEL = "org.nexpoly.dev9001.offline"


def mount(src, target, *, writable=False):
    if src.resolve(strict=True) != src or "," in str(src):
        raise ValueError("Invalid bind source")
    return ["--mount", f"type=bind,src={src},dst={target}" + ("" if writable else ",readonly")]


def private_bytes(path, limit=128):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path,flags),"rb") as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode)!=0o600 or
                info.st_nlink!=1 or info.st_uid!=os.getuid() or not 0 < info.st_size <= limit):
            raise ValueError("Invalid private exchange file")
        value = file.read(limit+1)
        if len(value)!=info.st_size:
            raise ValueError("Exchange file changed during read")
        return value


def selected_gpu(value):
    if not re.fullmatch(r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",value):
        raise ValueError("Pass an idle local GPU by full UUID")
    device, free, utilization = run("nvidia-smi","-i",value,
        "--query-gpu=uuid,memory.free,utilization.gpu","--format=csv,noheader,nounits").split(", ")
    processes = run("nvidia-smi","-i",value,"--query-compute-apps=pid","--format=csv,noheader,nounits")
    if device!=value or int(free)<22000 or int(utilization)>5 or processes:
        raise RuntimeError("Selected Instruct GPU has current consumers or inadequate free memory")
    return device


def post(path, route, payload, headers=None):
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(10)
        peer.connect(str(path))
        client = http.client.HTTPConnection("localhost",timeout=10)
        client.sock = peer
        try:
            client.request("POST",route,json.dumps(payload).encode(),
                           {"Content-Type":"application/json",**(headers or {})})
            with client.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError(f"Unexpected local service status {response.status}")
                return json.loads(response.read(262144))
        finally:
            client.close()


def verify_interruption(proof, foreground, log):
    if not isinstance(proof,dict) or set(proof)!={"candidates"}:
        raise ValueError("Invalid interruption proof")
    candidates=proof["candidates"]
    if (not isinstance(candidates,list) or not candidates or
            not all(isinstance(k,str) and re.fullmatch("[a-f0-9]{16}",k) for k in candidates)):
        raise ValueError("Missing running-turn candidates")
    if (not isinstance(foreground,dict) or set(foreground)!={"request"} or
            foreground["request"] not in candidates or len(set(candidates))!=len(candidates)):
        raise ValueError("Interrupted foreground request absent from PG")
    cancelled = re.findall(r"local_model_finished request=([a-f0-9]{16}) cancelled=True elapsed_ms=([0-9]+) eos=False ", log)
    matches = [int(duration) for key,duration in cancelled if key == foreground["request"]]
    if len(matches)!=1:
        raise RuntimeError("No unique non-EOS provider cancellation matched the PG foreground turn")
    print("PASS non-EOS cancellation of running turn matched in PG and provider, elapsed ms",matches[0])


def worker_log(cid):
    output=subprocess.run(["docker","logs","--tail","2500",cid],capture_output=True,text=True,check=True)
    return output.stdout+"\n"+output.stderr


def aggregate_logs(kind, cid):
    # Never emit payloads, credential files, conversation text or raw gateway logs.
    lines=worker_log(cid).splitlines()
    if kind=="provider":
        prefill = [s for s in lines if "local_model_prefill " in s]
        batches = [int(m[1]) for s in prefill if (m:=re.search(r" size=(\d+)",s))]
        hits = sum(bool(re.search(r"public_prefix=[1-9]",s)) for s in prefill)
        cancelled=sum("local_model_finished" in s and "cancelled=True" in s and "eos=False" in s for s in lines)
        print("M4 provider interrupted before EOS",cancelled)
        print("M4 provider prefill",len(prefill),"public prefix hits",hits,"max batch",max(batches,default=0))
    for line in lines[-20:]:
        if re.match(r"^(?:[a-zA-Z]+\.)*[A-Za-z]+(?:Error|Exception):",line):
            print(kind,"exception",line.split(":")[0])


@contextmanager
def private_container(kind, endpoint, args):
    tag = uuid4().hex
    assert kind in ("gateway","provider")
    base = ["docker","create","--pull=never","--network=none","--read-only","--cap-drop=ALL",
            "--label",LABEL+"="+tag,"--security-opt=no-new-privileges","--user",f"{os.getuid()}:{os.getgid()}",
            "--log-opt","max-size=2m","--log-opt","max-file=1"]
    cid = run(*base,*args)
    assert re.fullmatch(r"[0-9a-f]{64}", cid)
    def live():
        return run("docker","inspect","--format","{{.State.Status}}",cid)
    try:
        run("docker","start",cid)
        def listening():
            if live()!="running":
                raise RuntimeError(kind+" did not start")
            if not endpoint.is_socket():
                time.sleep(.55)
                return False
            return True
        wait_until(listening,seconds=180)
        yield cid
        if live()!="running":
            raise RuntimeError(kind+" stopped during rehearsal")
    finally:
        try:
            if live()=="running":
                run("docker","stop","--time","15",cid)
            aggregate_logs(kind,cid)
            assert run("docker","inspect","--format","{{.State.OOMKilled}}",cid)=="false"
        finally:
            run("docker","rm",cid)
            assert not run("docker","ps","-aq","--filter","label="+LABEL+"="+tag)


def research_file(base):
    target=base/"public-research.txt"
    cid=run("docker","create","--pull=never","--network=none","--entrypoint","/bin/true",IMAGE)
    try:
        run("docker","cp",cid+":/app/backend/cli/src/agent/prompt/research.txt",target)
    finally:
        run("docker","rm",cid)
    assert sha256(target.read_bytes()).hexdigest()==RESEARCH
    return target


@contextmanager
def provider(base, gpu, weights, twenty, *, mixed=False, model_cores=None):
    if os.getenv("DEV9001_CHAIN_HTTP") == "1":
        raise ValueError("Local model disabled for HTTP rehearsals")
    root=base/"edge/assistant"
    for path in (root,root/"gateway",root/"generations",base/"provider",base/"m4receipts"):
        path.mkdir(mode=0o700)
    (root/"generations").chmod(0o755)
    if weights.resolve(strict=True)!=weights or weights.name!="Qwen2.5-7B-Instruct":
        raise ValueError("Expected the reviewed offline Instruct release")
    cpu=local_model_placement(model_cores or "48,49,50,51")
    opts=instruct_gpu_options(selected_gpu(gpu),cpu,weights)
    batch=2 if twenty else 1
    env={"M4_MODEL_RECEIPTS":"/m4receipts/receipts.sqlite","PYTHONPATH":"/app/backend",
         "PYTHONDONTWRITEBYTECODE":"1","HF_HUB_OFFLINE":"1","TRANSFORMERS_OFFLINE":"1",
         "M4_PUBLIC_RESEARCH_PREFIX":"1","M4_LOCAL_MODEL_QUEUE":"1","M4_LOCAL_BATCH_SIZE":str(batch),
         "OMP_NUM_THREADS":"4","MKL_NUM_THREADS":"4","OPENBLAS_NUM_THREADS":"1",
         "TOKENIZERS_PARALLELISM":"false","HOME":"/tmp"}
    endpoint=base/"provider/model.sock"
    args=["--tmpfs","/tmp:rw,nosuid,size=96m","--memory","22g","--memory-swap","22g",
          "--cpus","4","--cpuset-cpus",cpu["cpus"],"--pids-limit","192",
          *mount(ROOT/"backend","/app/backend"),*mount(research_file(base),"/m4-public-research.txt"),
          *mount(weights,"/model"),*mount(base/"provider","/m4provider",writable=True),
          *mount(base/"m4receipts","/m4receipts",writable=True),*opts,
          *[x for k,v in env.items() for x in ("-e",k+"="+v)],
          API_IMAGE,"python","-m","uvicorn","app.auth.openscience_m4_provider:create_app","--factory",
          "--uds","/m4provider/model.sock","--no-access-log","--no-proxy-headers"]
    with private_container("provider",endpoint,args) as cid:
        result=post(endpoint,"/tokenize",{"messages":[{"role":"user","content":"Hello"}],"max_output":12})
        assert result["input_tokens"]>0
        print("PASS local offline Qwen2.5-7B-Instruct BF16 verified on one GPU, batch",batch)
        yield
        if not mixed:
            verify_interruption(json.loads(private_bytes(base/"pg/interrupted.json",4096)),
                                json.loads(private_bytes(base/"edge/running-request.json")),worker_log(cid))


@contextmanager
def gateway(base):
    root=base/"edge/assistant"
    pg=base/"pg"
    keys = [private_bytes(pg/name).strip() for name in ("gateway.key","model.key","key")]
    ingress=secrets.token_urlsafe(40).encode()
    assert len({ingress,*keys})==4 and all(re.fullmatch(rb"[A-Za-z0-9_-]{32,128}",k) for k in keys)
    manager.write_atomic(root/"ingress.key",ingress,0o600)
    manager.write_atomic(root/"model.key",keys[1],0o600)
    endpoint=root/"gateway/gateway.sock"
    args=["--memory","384m","--memory-swap","384m","--cpus","1","--pids-limit","96",
          *mount(root/"gateway","/ipc",writable=True),*mount(pg/"authority.sock","/nexpoly/auth.sock"),
          *mount(root/"ingress.key","/ingress"),*mount(pg/"gateway.key","/gw"),
          "-e","OPENSCIENCE_M3_INGRESS_KEY_FILE=/ingress","-e","OPENSCIENCE_M3_GATEWAY_KEY_FILE=/gw",
          "-e","OPENSCIENCE_M3_PARENT_ORIGIN=https://app.dev.test:9001",GATEWAY]
    with private_container("gateway",endpoint,args):
        probe=post(endpoint,"/mcp",{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}},
                   {"authorization":"Bearer "+ingress.decode(),"accept":"application/json, text/event-stream"})
        names=[tool["name"] for tool in probe["result"]["tools"]]
        assert len(names)==6 and "predict_polymer_properties" in names
        print("PASS pinned M3 gateway, private MCP socket, distinct service identities")
        yield
