"""Prepare a read-only tooling overlay for the reviewed November workspace runtime."""

import hashlib
import json
from pathlib import Path
import re
import runpy
import shutil
import subprocess

HERE = Path(__file__).resolve().parent
IMAGE = "sha256:91c29f44773ef3e82ba7cdbd1a457cc5c0d7065975d4918ae47e21a3e6332859"
SOURCES = {
    "prompt": ("session/prompt.ts", "0b8c811b1872384f2ca22a576eb655fca8eb468a5d31aae307cb1b82f66704a1"),
    "server": ("server/server.ts", "8391babd70cd487e430851c9df7364d1e526462bc498cebf62f23a0ccf2171e5"),
}
SESSION_LIST_SOURCES = {
    "session-index": ("session/index.ts", "e13db202b77533f208cea601989f72781a3358f5b615e85474646c1bf7bd677c"),
    "storage": ("storage/storage.ts", "88b5385285c74bd265b2b3cac7c68426f601d5439fbd20f08f019d6ea1a7fc6d"),
    "records": ("storage/records.ts", "59aa62d76634da184a1c6210bd99f8ff2e033fa9f4bb3f162c0f515696f9e085"),
}
ACTION_MESSAGE = ("session/message-v2.ts", "602a187c2214c61d504b47d77d8ba2980594959926c997c61f18a5bd33f5e5ee")
MESSAGE_SUMMARY = ("session/summary.ts", "43958339067b3c6007c302020d275709468bc7f051ea55b416e7c844eee71714")


# The reviewed image's server.ts wires the per-user activity middleware as
# ops/openscience-per-user-dev/install_patch.mjs does. The overlay replaces that wiring
# with the current middleware from /m3-code, which also clears a cancelled session's
# prompts while draining and reports whether unanswered prompts are all that is pending.
ACTIVITY = HERE.parent / "openscience-per-user-dev" / "activity.mjs"
ACTIVITY_IMPORT = (
    'import { createActivityMiddleware } from "./nexpoly-m1-activity.mjs"',
    'import { createActivityMiddleware, rejectPendingInput, withWaitingSessions } from "/m3-code/activity.mjs"',
)
ACTIVITY_WIRING = (
    """        .use(createActivityMiddleware(() => Instance.inspectActive(async () => ({
          statuses: SessionStatus.list(), permissions: await PermissionNext.list(), questions: await Question.list(),
        })), listener => GlobalBus.on("event", listener)))
""",
    """        .use(createActivityMiddleware(() => Instance.inspectActive(async () => withWaitingSessions({
          statuses: SessionStatus.list(), permissions: await PermissionNext.list(), questions: await Question.list(),
        }, {
          parent: async id => (await Session.get(id)).parentID,
          latest: async id => (await Session.messages({ sessionID: id, limit: 1 })).at(-1),
        })), listener => GlobalBus.on("event", listener),
        sessionID => Instance.inspectActive(() => rejectPendingInput(sessionID, {
          questions: () => Question.list(), permissions: () => PermissionNext.list(), statuses: () => SessionStatus.list(),
          parent: async id => (await Session.get(id)).parentID,
          rejectQuestion: id => Question.reject(id),
          rejectPermission: id => PermissionNext.reply({ requestID: id, reply: "reject" }),
        }))))
""",
)


def anchor(source, old, new):
    if source.count(old) != 1:
        raise ValueError("Unexpected OpenScience source anchor")
    return source.replace(old, new)


def wire_activity(source):
    """Point the reviewed server's activity wiring at the overlay's middleware.

    A missing question, permission or session primitive fails closed at run time: the
    cleanup reports an error and the probe never reports input_only.
    """
    for old, new in (ACTIVITY_IMPORT, ACTIVITY_WIRING):
        source = anchor(source, old, new)
    return source


def wire_message_title(source):
    # Keep the session diff and each message's updated diffs. Share only the
    # expensive title computation started both before and after a model step.
    first = '      const agent = await Agent.get("title")'
    last = '      const result = await stream.text\n      log.info("title", { title: result })'
    start, end = source.index(first), source.index(last)
    # Preserve the indentation of the embedded prompt template byte for byte.
    task = source[start:end] + "        return stream.text"
    source = anchor(source, source[start:end] + last, (
        "      const result = await messageTitle(userMsg.sessionID, userMsg.id, async () => {\n"
        + task + "\n      })\n      if (result === undefined) return"
    ))
    return 'import { messageTitle } from "/m3-code/instance.mjs"\n' + source


def wire_session_list(name, source):
    """Read the current project files directly. Keep the upstream query, order and legacy layout."""
    if name == "session-index":
        return anchor(source, '''    for (const item of await Storage.list(["session", project.id])) {
      yield Storage.read<Info>(item)
    }''', '''    yield* Storage.sessionValues<Info>(project.id)''')
    if name == "storage":
        before = "  export async function list(prefix: string[]) {"
        return anchor(source, before, '''  export async function* sessionValues<T>(projectID: string) {
    const current = await state()
    if (current.mode === "records") {
      yield* current.store.sessionValues<T>(projectID)
      return
    }
    for (const key of await list(["session", projectID])) yield read<T>(key)
  }

''' + before)
    if name == "records":
        before = "      async read<T>(key: string[]) {"
        return anchor(source, before, '''      async *sessionValues<T>(projectID: string) {
        const ids = await folders(layout.project(projectID).sessions)
        // Small bounded batches overlap file I/O without opening the entire history at once.
        for (let offset = 0; offset < ids.length; offset += 4) {
          const rows = await Promise.allSettled(ids.slice(offset, offset + 4).map(async id => {
            const target = layout.session(projectID, id).info
            using _ = await Lock.read(target)
            return await load<T>(target)
          }))
          for (const row of rows) {
            if (row.status === "fulfilled") yield row.value
            else if (!(row.reason instanceof NotFoundError) && row.reason?.code !== "EISDIR") throw row.reason
          }
        }
      },
''' + before)
    raise ValueError("Unexpected session list source")


def reviewed_image(image):
    if image == IMAGE:
        return
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("Expected immutable development image ID")
    # A release may have a new digest for its build metadata alone. Retain
    # the original scoped-runtime pin for changes to executable code/config.
    original, candidate = json.loads(subprocess.check_output(["docker", "image", "inspect", IMAGE, image]))

    def runtime(data):
        config = dict(data["Config"])
        config.pop("Labels", None)
        return data["RootFS"], data["Architecture"], data["Os"], data.get("Variant"), config

    if runtime(original) != runtime(candidate):
        raise ValueError("The scoped workspace requires an explicitly reviewed runtime image")


def model_settings(fixture=None, model_id="qwen2.5-7b", queued_model=False):
    model_name, output = {"qwen2.5-7b": ("Qwen2.5-7B", 128), "qwen2.5-7b-instruct": ("Qwen2.5-7B-Instruct", 256),
                          "deepseek-v4-flash-agent": ("DeepSeek V4 Flash", 1024)}[model_id]
    protocols = {"m4local": "@ai-sdk/openai-compatible", "m4local-responses": "@ai-sdk/openai"}
    providers = {
        name: {
            "npm": sdk,
            "name": model_name + " · " + ("Responses" if name.endswith("-responses") else "Chat Completions"),
            "options": {"baseURL": "http://m4-model.invalid/v1", "apiKey": "local-transport", "timeout": 900000 if queued_model else 300000},
            "models": {model_id: {"name": model_name, "limit": {"context": 16384, "output": output}}},
        } for name, sdk in protocols.items()
    }
    if fixture is not None:
        providers["m0fixture"] = fixture
    # The November runtime titles each turn via the global small_model, including
    # deterministic M3 tool calls. Only the explicit verification stack uses a local title model.
    main = "m4local/" + model_id
    return dict(model=main, small_model="m0fixture/m0" if fixture is not None else main,
                enabled_providers=list(providers), provider=providers)


def prepare(root, registry, adapters=False, m4=False, verify_retries=False, model_id="qwen2.5-7b", queued_model=False, cache_public=False,
            fresh_session_list=False, *, dev9001_titles=False):
    state = json.loads((registry / "registry.json").read_text())
    image = state["image"]
    if dev9001_titles and (image != IMAGE or state.get("format") != 7
                           or state.get("dev9001", {}).get("environment") != "dev-9001"
                           or model_id != "qwen2.5-7b-instruct" or not m4 or not queued_model or verify_retries):
        raise ValueError("Expected the pinned dev-9001 queued Instruct assistant")
    reviewed_image(image)
    root.mkdir()
    cid = subprocess.check_output(
        [
            "docker",
            "create",
            "--pull=never",
            "--network",
            "none",
            "--entrypoint",
            "/bin/true",
            image,
        ],
        text=True,
    ).strip()
    try:
        if cache_public:
            public = root / "public-research.txt"
            subprocess.run(["docker", "cp", cid + ":/app/backend/cli/src/agent/prompt/research.txt", str(public)],
                           check=True)
            if hashlib.sha256(public.read_bytes()).hexdigest() != "b205871ffcda34bff41a932aa4958dd386a52d93e294b3615d279829a71d2ec6":
                raise ValueError("Unexpected immutable workspace research prompt")
        sources = dict(SOURCES)
        if fresh_session_list:
            sources.update(SESSION_LIST_SOURCES)
            sources["message-v2"] = ACTION_MESSAGE
            patch_action_trace = runpy.run_path(str(HERE / "action_trace.py"))["patch_source"]
            shutil.copyfile(HERE / "action-trace.mjs", root / "action-trace.mjs")
        if m4:
            if queued_model and (model_id == "deepseek-v4-flash-agent" or dev9001_titles):
                sources["summary"] = MESSAGE_SUMMARY
            sources.update(
                processor=(
                    "session/processor.ts",
                    "6d8b8a69ec43f3d2ba296588efe42cd2c45d3dd98af7400fecc40000f7f5a0ea",
                ),
                llm=(
                    "session/llm.ts",
                    "0c6478cbf5e4efbc87dade8c75105de339955f25a01a0023593ee8af8b2e8a62",
                ),
                provider=(
                    "provider/provider.ts",
                    "9cd397849a731c6c10166e05f1656eeb40f7ada89a794579db453c92b948644c",
                ),
            )
        for name, (src, digest) in sources.items():
            file = root / (name + ".ts")
            subprocess.run(
                ["docker", "cp", cid + ":/app/backend/cli/src/" + src, str(file)],
                check=True,
            )
            if hashlib.sha256(file.read_bytes()).hexdigest() != digest:
                raise ValueError("Unrecognized M1 " + name)
            source = file.read_text()
            if name in SESSION_LIST_SOURCES:
                source = wire_session_list(name, source)
            elif name == "summary":
                source = wire_message_title(source)
            elif name == "server":
                source = wire_activity(source)
                source = 'import { withToolTurn } from "/m3-code/instance.mjs"\n' + anchor(
                    source,
                    "        .use(devBoundary)",
                    "        .use(devBoundary)\n        .use(withToolTurn)",
                )
                if adapters:
                    source = 'import { draftMessages, draftProof, latestUser } from "/m3-code/draft-bridge.ts"\n' + source
                    source = anchor(source, "        .use(withToolTurn)",
                                    '        .use(withToolTurn)\n        .post("/nexpoly/private/draft-evidence/:adapter", draftProof)')
                    # Both adapters use the same canonical lookup and receipt semantics.
                    get_messages = """getMessages: async (sessionID) => {
            await Session.get(sessionID)
            return Session.messages({ sessionID, limit: 1000 })
          }"""
                    latest_user = """const messages = await Session.messages({ sessionID, limit: 1000 })
            const user = messages.findLast(message => message.info.role === "user")?.info"""
                    if source.count(get_messages) != 2 or source.count(latest_user) != 4:
                        raise ValueError("Unexpected November draft history hooks")
                    source = source.replace(get_messages, "getMessages: draftMessages")
                    source = source.replace(latest_user, "const user = await latestUser(sessionID)")
            elif name == "processor":
                source = anchor(source, "    busyStatus?:", """    recoverPredictionError?: (message: MessageV2.Assistant, error: ReturnType<typeof MessageV2.fromError>) => Promise<boolean>
    busyStatus?:""")
                source = anchor(source, "    let needsCompaction = false", "    let predictionRecovered = false\n    let needsCompaction = false")
                source = anchor(source, "            if (!overflow) {", """            if (!overflow && !input.abort.aborted && input.recoverPredictionError)
              predictionRecovered = await input.recoverPredictionError(input.assistantMessage, error)
            if (!overflow && !predictionRecovered) {""")
                source = anchor(source, '          if (blocked) return "stop"', '          if (blocked || predictionRecovered) return "stop"')
            elif name == "llm":
                background = ", input.small === true" if queued_model else ""
                source = 'import { modelHeaders } from "/m3-code/instance.mjs"\n' + anchor(
                    source,
                    "        ...input.model.headers,\n        ...headers,",
                    '        ...input.model.headers,\n        ...headers,\n        ...(["m4local", "m4local-responses"].includes(input.model.providerID) ? modelHeaders(input.sessionID, input.user.id' + background + ') : {}),',
                )
            elif name == "provider":
                source = 'import { modelFetch } from "/m3-code/instance.mjs"\n' + anchor(
                    source,
                    '      const customFetch = options["fetch"]',
                    '      const customFetch = ["m4local", "m4local-responses"].includes(model.providerID) ? modelFetch : options["fetch"]',
                )
            elif name == "prompt":
                source = 'import { rememberTurn, toolsForTurn } from "/m3-code/instance.mjs"\n' + source
                source = anchor(
                    source,
                    "    await Session.touch(input.sessionID)\n\n    // this is backwards",
                    "    rememberTurn(input.sessionID, message.info.id)\n    await Session.touch(input.sessionID)\n\n    // this is backwards",
                )
                prediction_card = ", true" if m4 and queued_model and model_id == "deepseek-v4-flash-agent" else ""
                source = anchor(
                    source,
                    "const mcp = await MCP.tools(input.session.id)",
                    "const mcp = { ...await MCP.tools(input.session.id), ...await toolsForTurn(input, jsonSchema" + prediction_card + ") }",
                )
                source = anchor(
                    source,
                    '        await ctx.ask({\n          permission: "mcp",\n          metadata: {},',
                    """        const approval = key === "capability_gateway_dft_job_submit" && item.prepare ? await item.prepare(args, opts) : null
        await ctx.ask({
          permission: "mcp",
          metadata: approval ? { operation_id: approval.operation_id, arguments: args } : {},""",
                )
                if m4:
                    source = 'import { createPredictionRecovery } from "/m3-code/instance.mjs"\n' + source
                    source = anchor(source, "    let step = 0", "    const recoverPrediction = createPredictionRecovery()\n    let step = 0")
                    source = anchor(source, "      const processor = SessionProcessor.create({", """      const processor = SessionProcessor.create({
        recoverPredictionError: (message, error) => recoverPrediction.onError(message, lastAssistant?.id, error, abort,
          MessageV2.parts, Session.updatePart, () => Identifier.ascending("part")),""")
                    source = anchor(source, '      if (result === "stop") break\n      if (result === "overflow") {', """      if (result === "continue" && !abort.aborted) {
        await recoverPrediction(processor, lastAssistant?.id, MessageV2.parts, Session.updatePart, Session.updateMessage)
      }
      if (result === "stop") break
      if (result === "overflow") {""")
            if fresh_session_list:
                source = patch_action_trace(name, source)
            file.write_text(source)
        if adapters:
            bridge = root / "capability-form-bridge.mjs"
            subprocess.run(
                [
                    "docker",
                    "cp",
                    cid + ":/app/backend/cli/src/server/capability-form-bridge.mjs",
                    str(bridge),
                ],
                check=True,
            )
            if (
                hashlib.sha256(bridge.read_bytes()).hexdigest()
                != "1a4f06aa1cf13e56f409db4bd9aa11c04cb9f9c6df9f70931e4e8ee8be883889"
            ):
                raise ValueError("Unexpected November confirmation bridge")
            source = 'import { formTool } from "/m3-code/instance.mjs"\n' + bridge.read_text()
            source = anchor(
                source,
                "callMcp = createCapabilityUiMcpCaller(adapter)",
                """callMcp = async (name,args) => {
    const result = await formTool(name,args)
    const output = result?.structuredContent
    if (result?.isError || !output?.ok) {
      const error = output?.error
      throw new BridgeError(error?.code || "DRAFT_UNAVAILABLE",error?.message || "Draft unavailable",
        [400,401,403,404,409,422,429,503].includes(error?.http_status) ? error.http_status : 409)
    }
    return output
  }""",
            )
            # Two tabs and the parameter card may read the same draft concurrently.
            # The adapter serializes local reconciliation. Only mutating form actions
            # need the bridge lock that protects persistence of the conversation receipt.
            source = anchor(
                source,
                '      if (active.has(lock)) throw new BridgeError("DRAFT_BUSY", "A draft action is already in progress for this conversation.", 409)\n      active.add(lock)\n      acquired = true',
                """      if (body.action !== "get") {
        if (active.has(lock)) throw new BridgeError("DRAFT_BUSY", "A draft action is already in progress for this conversation.", 409)
        active.add(lock)
        acquired = true
      }""",
            )
            source = anchor(source, "getMessages(body.session_id)", "getMessages(adapter, body)")
            bridge.write_text(source + "\nexport { draftEvidence, matchingReceipt }\n")
            shutil.copyfile(HERE / "draft-bridge.ts", root / "draft-bridge.ts")
    finally:
        subprocess.run(["docker", "rm", cid], check=True, stdout=subprocess.DEVNULL)
    for name in ["model.py", "instance.mjs", "draft-history.mjs"]:
        shutil.copyfile(HERE / name, root / name)
    shutil.copyfile(ACTIVITY, root / "activity.mjs")
    config = json.loads((registry / "config.json").read_text())
    config["permission"].update(
        {
            "capability_gateway_*": "allow",
            "mcp": {
                "*": "deny",
                "capability_gateway_*": "allow",
                "capability_gateway_dft_job_submit": "ask",
            },
        }
    )
    if m4:
        # Qwen always uses its delegated Unix socket. The isolated retry drill
        # also keeps the deterministic, loopback-only M3 tool-selection model.
        if not verify_retries:
            (root / "model.py").write_text(
                "import asyncio, runpy\nasyncio.run(runpy.run_path('/m2-loopback.py')['main']())\n"
            )
        fixture = config["provider"]["m0fixture"] if verify_retries else None
        config.update(model_settings(fixture, model_id, queued_model))
        for tool in [
            "knowledge_service_kb_search",
            "knowledge_service_kb_read_citation",
        ]:
            config["permission"][tool] = "allow"
            config["permission"]["mcp"][tool] = "allow"
    (root / "config.json").write_text(json.dumps(config))
    if image != IMAGE:
        (root / "workspace-image").write_text(image + "\n")
    root.chmod(0o755)
    for f in root.iterdir():
        f.chmod(0o444)
