// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import type { StructureEditorHandle } from "./editor";
import { createKetcherAdapter } from "./editor";
import { StructureWorkspace } from "./workspace";

function ket(smiles: string, x = 1, text = "") {
  return JSON.stringify({ root: { nodes: smiles || text ? [{ $ref: "mol0" }] : [] },
    mol0: { atoms: smiles ? [{ label: "C", location: [x, 0, 0], selected: true }] : [], text }, smiles });
}
function editorFixture() {
  let smiles = "";
  let document = ket("");
  const listeners = new Set<() => void>();
  const editor: StructureEditorHandle = {
    getSmiles: vi.fn(async () => smiles),
    getKet: vi.fn(async () => document),
    getMolfile: vi.fn(async () => "molfile"),
    setMolecule: vi.fn(async (source) => {
      if (source.startsWith("{")) { document = source; smiles = JSON.parse(source).smiles; }
      else { smiles = source; document = ket(source); }
      listeners.forEach((listener) => listener());
    }),
    clear: vi.fn(async () => {
      smiles = ""; document = ket(""); listeners.forEach((listener) => listener());
    }),
    generateImage: vi.fn(async () => new Blob()),
    subscribeChange: vi.fn((listener) => {
      listeners.add(listener); return () => { listeners.delete(listener); };
    }),
    settle: async () => {}
  };
  return { editor, listeners,
    edit(nextSmiles: string, x = 1, text = "") {
      smiles = nextSmiles; document = ket(smiles, x, text); listeners.forEach((listener) => listener());
    }
  };
}
async function mounted(smiles = "CC", standardize?: (smiles: string) => Promise<string>) {
  const workspace = new StructureWorkspace(smiles, standardize);
  const fixture = editorFixture();
  const lease = workspace.mountEditor();
  await lease.initialize(fixture.editor);
  await workspace.saveSnapshot();
  return { workspace, lease, ...fixture };
}
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

describe("shared structure documents", () => {
  it("restores the full KET after an assistant replacement and leaves the candidate unrecorded", async () => {
    const { workspace, lease, edit } = await mounted();
    edit("CC", 18, "original position and label");
    await workspace.saveSnapshot();
    const original = workspace.getSnapshot();
    const signal = new AbortController().signal;
    const candidate = await workspace.replaceForAssistant({ smiles: "CO", ket: null }, original.revision, signal);
    expect(workspace.hasUnrecordedChanges()).toBe(true);
    expect(candidate.previous.ket).toEqual(original.ket);
    await workspace.replaceForAssistant(candidate.previous, candidate.snapshot.revision, signal);
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CC", ket: original.ket });
    lease.dispose();
  });

  it("rejects changed revisions and pending drafts and can undo onto an empty editor", async () => {
    const { workspace, lease, editor } = await mounted("");
    const initial = workspace.getSnapshot();
    const next = { smiles: "CCO", ket: null };
    const signal = new AbortController().signal;
    const applied = await workspace.replaceForAssistant(next, initial.revision, signal);
    const writes = vi.mocked(editor.setMolecule).mock.calls.length;
    await expect(workspace.replaceForAssistant(next, initial.revision, signal)).rejects.toMatchObject({ name: "AbortError" });
    workspace.setDraft("CC(");
    await expect(workspace.replaceForAssistant(applied.previous, applied.snapshot.revision, signal)).rejects.toMatchObject({ name: "AbortError" });
    expect(vi.mocked(editor.setMolecule)).toHaveBeenCalledTimes(writes);
    workspace.setDraft(next.smiles);
    await workspace.replaceForAssistant(applied.previous, applied.snapshot.revision, signal);
    expect(workspace.getSnapshot()).toMatchObject({ ket: initial.ket, smiles: "", dirty: false });
    lease.dispose();
  });

  it("clears a failed autosave notice only after a later snapshot succeeds", async () => {
    vi.useFakeTimers();
    const { workspace, editor, edit, lease } = await mounted();
    vi.mocked(editor.getKet).mockRejectedValueOnce(new Error("Transient export failure"));
    edit("CO");
    await vi.advanceTimersByTimeAsync(300);
    expect(workspace.getSnapshot().notice).toContain("最新画板暂未保存");
    expect(workspace.getSnapshot().smiles).toBe("CC");
    expect(await workspace.saveSnapshot()).toEqual({ status: "saved" });
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CO", dirty: false, notice: null });
    lease.dispose();
  });

  it("retains the autosave warning while a retry still fails", async () => {
    vi.useFakeTimers();
    const { workspace, editor, edit, lease } = await mounted();
    const saved = workspace.getSnapshot().ket;
    vi.mocked(editor.getKet).mockRejectedValue(new Error("Export unavailable"));
    edit("CO");
    await vi.advanceTimersByTimeAsync(300);
    const warning = workspace.getSnapshot().notice;
    expect(warning).toContain("最新画板暂未保存");
    expect((await workspace.saveSnapshot()).status).toBe("failed");
    expect(workspace.getSnapshot()).toMatchObject({ ket: saved, notice: warning });
    lease.dispose();
  });

  it("keeps unsynchronized draft warnings when the canvas itself saves successfully", async () => {
    const { workspace, editor, lease } = await mounted();
    workspace.setDraft("CC(", "Incomplete SMILES");
    workspace.recoverForNavigation("failed");
    lease.dispose();
    const warning = workspace.getSnapshot().notice;
    expect(warning).toContain("文本草稿尚未完成同步");
    const next = workspace.mountEditor();
    await next.initialize(editor);
    expect((await workspace.saveSnapshot()).status).toBe("saved");
    expect(workspace.getSnapshot()).toMatchObject({ draft: "CC(", notice: warning });
    next.dispose();
  });

  it("adopts a declared startup document once and retains its layout through restore checks", async () => {
    const workspace = new StructureWorkspace();
    const fixture = editorFixture();
    fixture.edit("CCO", 19, "URL label");
    const lease = workspace.mountEditor();
    await lease.initialize(fixture.editor, { adoptInitialDocument: true });
    expect(workspace.getSnapshot()).toMatchObject({ status: "ready", smiles: "CCO", draft: "CCO", revision: 1 });
    expect(workspace.getSnapshot().ket).toContain("URL label");
    expect(fixture.editor.clear).not.toHaveBeenCalled();
    lease.dispose();
  });

  it("a late startup import cannot replace a newer accepted document", async () => {
    const workspace = new StructureWorkspace();
    const fixture = editorFixture();
    fixture.edit("CCO");
    let release!: (value: string) => void;
    vi.mocked(fixture.editor.getKet).mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
    const lease = workspace.mountEditor();
    const pending = lease.initialize(fixture.editor, { adoptInitialDocument: true });
    workspace.commitSmiles("CCN");
    release(ket("CCO"));
    await pending;
    expect(workspace.getSnapshot()).toMatchObject({ status: "ready", smiles: "CCN", draft: "CCN" });
    expect(await fixture.editor.getSmiles()).toBe("CCN");
    lease.dispose();
  });

  it("leaves a restoring owner with the saved layout and invalid draft without exporting or remounting", async () => {
    const { workspace, lease, editor, edit } = await mounted();
    edit("CC", 19, "saved annotation");
    await workspace.saveSnapshot();
    lease.dispose();
    const next = workspace.mountEditor();
    workspace.setDraft("CC(", "invalid");
    const before = workspace.getSnapshot();
    vi.mocked(editor.getKet).mockClear();
    expect(await workspace.saveForNavigation()).toEqual({ status: "saved" });
    expect(workspace.getSnapshot()).toEqual(before);
    expect(workspace.getSnapshot().status).toBe("loading");
    expect(editor.getKet).not.toHaveBeenCalled();
    expect(workspace.getSnapshot().notice).toBeNull();
    next.dispose();
  });

  it("leaves a pristine loading document without confusing it with an unconfirmed clear", async () => {
    const workspace = new StructureWorkspace();
    const lease = workspace.mountEditor();
    expect(await workspace.saveForNavigation()).toEqual({ status: "saved" });
    expect(workspace.getSnapshot()).toMatchObject({ status: "loading", ket: null, notice: null, mountKey: 0 });
    workspace.commitSmiles("CC");
    expect((await workspace.saveForNavigation()).status).toBe("failed");
    lease.dispose();
  });

  it("preserves an externally validated write that arrives during destination initialization", async () => {
    const { workspace, lease } = await mounted();
    lease.dispose();
    const next = workspace.mountEditor();
    workspace.setSmiles("*CO*");
    await Promise.resolve();
    expect(await workspace.saveForNavigation()).toEqual({ status: "saved" });
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "*CO*", ket: null, draft: "*CO*", notice: null });
    next.dispose();
    const fixture = editorFixture();
    const destination = workspace.mountEditor();
    await destination.initialize(fixture.editor);
    expect(await fixture.editor.getSmiles()).toBe("*CO*");
    destination.dispose();
  });

  it("retains a loading draft separately and clears its informational notice after acceptance", async () => {
    const workspace = new StructureWorkspace("CC");
    const lease = workspace.mountEditor();
    workspace.setDraft("CO");
    expect((await workspace.saveForNavigation()).status).toBe("saved");
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CC", draft: "CO", notice: "文本草稿已保留，画板就绪后将继续同步。" });
    workspace.setSmiles("CO");
    await Promise.resolve();
    expect(workspace.getSnapshot().notice).toBeNull();
    lease.dispose();
  });

  it("reuses a clean snapshot for navigation but captures a new layout at the same SMILES", async () => {
    const { workspace, editor, edit, lease } = await mounted();
    vi.mocked(editor.getKet).mockClear();
    vi.mocked(editor.getSmiles).mockClear();
    expect((await workspace.saveForNavigation()).status).toBe("saved");
    expect(editor.getKet).not.toHaveBeenCalled();
    edit("CC", 47, "new annotation");
    expect((await workspace.saveForNavigation()).status).toBe("saved");
    expect(editor.getKet).toHaveBeenCalledOnce();
    expect(editor.getSmiles).toHaveBeenCalledOnce();
    expect(JSON.parse(workspace.getSnapshot().ket!).mol0).toMatchObject({ text: "new annotation", atoms: [{ location: [47, 0, 0] }] });
    lease.dispose();
  });

  it("shares an in-flight autosave with navigation without duplicate SDK exports", async () => {
    vi.useFakeTimers();
    const { workspace, editor, edit, lease } = await mounted();
    let release!: (value: string) => void;
    vi.mocked(editor.getKet).mockClear().mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
    vi.mocked(editor.getSmiles).mockClear();
    edit("CO", 31, "latest layout");
    await vi.advanceTimersByTimeAsync(300);
    const first = workspace.saveSnapshot();
    const navigation = workspace.saveForNavigation();
    expect(navigation).toBe(first);
    expect(editor.getKet).toHaveBeenCalledOnce();
    expect(editor.getSmiles).toHaveBeenCalledOnce();
    release(ket("CO", 31, "latest layout"));
    expect((await navigation).status).toBe("saved");
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CO", dirty: false });
    lease.dispose();
  });

  it("does not reuse a snapshot while a mutation has begun but has not emitted an edit", async () => {
    vi.useFakeTimers();
    const { workspace, editor, edit, lease } = await mounted();
    const finish = workspace.beginMutation();
    let complete = false;
    const navigation = workspace.saveForNavigation().then(result => { complete = true; return result; });
    await vi.advanceTimersByTimeAsync(200);
    expect(complete).toBe(false);
    edit("");
    finish();
    await vi.advanceTimersByTimeAsync(40);
    expect((await navigation).status).toBe("saved");
    expect(await editor.getSmiles()).toBe("");
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "", dirty: false });
    lease.dispose();
  });

  it("still establishes the first full empty snapshot through autosave", async () => {
    vi.useFakeTimers();
    const workspace = new StructureWorkspace();
    const fixture = editorFixture();
    const lease = workspace.mountEditor();
    await lease.initialize(fixture.editor);
    await vi.advanceTimersByTimeAsync(300);
    expect(workspace.getSnapshot().ket).not.toBeNull();
    expect(JSON.parse(workspace.getSnapshot().ket!).root.nodes).toEqual([]);
    lease.dispose();
  });

  it("saves layout-only edits and restores KET including labels across owners", async () => {
    vi.useFakeTimers();
    const { workspace, editor, edit, lease, listeners } = await mounted();
    edit("CC", 17, "repeat unit");
    expect(workspace.getSnapshot().dirty).toBe(true);
    await vi.advanceTimersByTimeAsync(299);
    expect(JSON.parse(workspace.getSnapshot().ket!).mol0.atoms[0].location[0]).toBe(1);
    await vi.advanceTimersByTimeAsync(1);
    const saved = workspace.getSnapshot();
    expect(saved.smiles).toBe("CC");
    expect(JSON.parse(saved.ket!).mol0).toEqual({ atoms: [{ label: "C", location: [17, 0, 0] }], text: "repeat unit" });
    lease.dispose();
    expect(listeners.size).toBe(0);
    const next = workspace.mountEditor();
    await next.initialize(editor);
    expect(editor.setMolecule).toHaveBeenLastCalledWith(saved.ket);
    next.dispose();
  });

  it("does not persist transient empty KET alongside populated SMILES", async () => {
    vi.useFakeTimers();
    const { workspace, editor, lease } = await mounted();
    vi.mocked(editor.getKet).mockResolvedValueOnce(ket(""));
    const pending = workspace.saveSnapshot();
    await vi.advanceTimersByTimeAsync(80);
    expect(await pending).toEqual({ status: "saved" });
    expect(workspace.getSnapshot().smiles).toBe("CC");
    expect(JSON.parse(workspace.getSnapshot().ket!).root.nodes).toHaveLength(1);
    lease.dispose();
  });

  it("retries a read if the document changed during export", async () => {
    vi.useFakeTimers();
    const { workspace, editor, edit, lease } = await mounted();
    let release!: (ket: string) => void;
    vi.mocked(editor.getKet).mockImplementationOnce(() => new Promise((resolve) => { release = resolve; }));
    const pending = workspace.saveSnapshot();
    edit("CO", 23);
    release(ket("CC"));
    await vi.advanceTimersByTimeAsync(80);
    expect((await pending).status).toBe("saved");
    expect(workspace.getSnapshot().smiles).toBe("CO");
    expect(JSON.parse(workspace.getSnapshot().ket!).mol0.atoms[0].location[0]).toBe(23);
    lease.dispose();
  });

  it("retries transient empty SMILES without discarding populated KET", async () => {
    vi.useFakeTimers();
    const { workspace, editor, lease } = await mounted();
    vi.mocked(editor.getSmiles).mockResolvedValueOnce("");
    const pending = workspace.saveSnapshot();
    await vi.advanceTimersByTimeAsync(80);
    expect((await pending).status).toBe("saved");
    expect(workspace.getSnapshot().smiles).toBe("CC");
    lease.dispose();
  });

  it("does not interpret an empty export without a change event as deletion", async () => {
    vi.useFakeTimers();
    const { workspace, editor, lease } = await mounted();
    const previous = workspace.getSnapshot().ket;
    vi.mocked(editor.getSmiles).mockResolvedValue("");
    vi.mocked(editor.getKet).mockResolvedValue(ket(""));
    const pending = workspace.saveSnapshot();
    await vi.advanceTimersByTimeAsync(800);
    expect((await pending).status).toBe("failed");
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CC", ket: previous });
    lease.dispose();
  });

  it("rejects a late save from an unmounted owner", async () => {
    const { workspace, editor, lease } = await mounted();
    let release!: (ket: string) => void;
    vi.mocked(editor.getKet).mockImplementationOnce(() => new Promise((resolve) => { release = resolve; }));
    const pending = workspace.saveSnapshot();
    lease.dispose();
    workspace.commitSmiles("CO");
    release(ket("CC"));
    expect((await pending).status).toBe("failed");
    expect(workspace.getSnapshot().smiles).toBe("CO");
    expect(workspace.getSnapshot().ket).toBeNull();
  });

  it("navigation fallback restores a coherent snapshot, keeps draft, and expires the editor", async () => {
    const { workspace, editor, edit, lease, listeners } = await mounted();
    edit("CC", 3);
    await workspace.saveSnapshot();
    const saved = workspace.getSnapshot().ket;
    const oldEditor = workspace.getEditor()!;
    edit("CO", 9);
    workspace.setDraft("unfinished(", "SMILES 无效");
    const key = workspace.getSnapshot().mountKey;
    workspace.recoverForNavigation("timeout");
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CC", ket: saved, draft: "unfinished(", mountKey: key + 1 });
    expect(workspace.getSnapshot().notice).toContain("上一次保存");
    expect((await workspace.saveForNavigation()).status).toBe("saved");
    expect(workspace.getSnapshot().mountKey).toBe(key + 1);
    expect(listeners.size).toBe(0);
    await expect(oldEditor.setMolecule("CCC")).rejects.toMatchObject({ name: "AbortError" });
    expect(editor.setMolecule).not.toHaveBeenCalledWith("CCC");
    lease.dispose();
  });

  it("explicit deletion saves an empty document and cannot resurrect old SMILES", async () => {
    const { workspace, edit, editor, lease } = await mounted();
    edit("");
    await workspace.saveSnapshot();
    expect(workspace.getSnapshot().smiles).toBe("");
    lease.dispose();
    const next = workspace.mountEditor();
    await next.initialize(editor);
    expect(await editor.getSmiles()).toBe("");
    next.dispose();
  });

  it("reports when navigation has no recoverable snapshot without discarding the draft", () => {
    const workspace = new StructureWorkspace();
    workspace.setDraft("CC(", "invalid");
    workspace.recoverForNavigation("timeout");
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "", ket: null, draft: "CC(" });
    expect(workspace.getSnapshot().notice).toContain("暂无可恢复");
  });

  it("retries an initial import that resolves before the document is available", async () => {
    vi.useFakeTimers();
    const workspace = new StructureWorkspace("CC");
    const { editor } = editorFixture();
    vi.mocked(editor.setMolecule).mockImplementationOnce(async () => {});
    const lease = workspace.mountEditor();
    const pending = lease.initialize(editor);
    await vi.advanceTimersByTimeAsync(2500);
    await pending;
    expect(workspace.getSnapshot().status).toBe("ready");
    expect(editor.setMolecule).toHaveBeenCalledTimes(2);
    expect(await editor.getSmiles()).toBe("CC");
    lease.dispose();
  });

  it("a failed export preserves the previous document, including its KET", async () => {
    const { workspace, editor, lease } = await mounted();
    const before = workspace.getSnapshot();
    vi.mocked(editor.getSmiles).mockRejectedValueOnce(new Error("export failed"));
    expect((await workspace.saveSnapshot()).status).toBe("failed");
    expect(workspace.getSnapshot()).toMatchObject({ smiles: before.smiles, ket: before.ket });
    lease.dispose();
  });

  it("programmatic mutations suppress autosave until complete", async () => {
    vi.useFakeTimers();
    const { workspace, edit, editor, lease } = await mounted();
    vi.mocked(editor.getKet).mockClear();
    const finish = workspace.beginMutation();
    edit("");
    await vi.advanceTimersByTimeAsync(600);
    expect(editor.getKet).not.toHaveBeenCalled();
    edit("CO", 4);
    workspace.commitSmiles("CO");
    finish();
    await vi.advanceTimersByTimeAsync(300);
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CO", dirty: false });
    lease.dispose();
  });

  it("external text invalidates old KET only after validation, and ignores superseded responses", async () => {
    const complete = new Map<string, (value: string) => void>();
    const { workspace, lease } = await mounted("CC", (source) => new Promise((resolve) => { complete.set(source, resolve); }));
    lease.dispose();
    const saved = workspace.getSnapshot().ket;
    workspace.setSmiles("CO");
    workspace.setSmiles("CN");
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CC", ket: saved, draft: "CN" });
    complete.get("CN")!("CN");
    await Promise.resolve();
    complete.get("CO")!("CO");
    await Promise.resolve();
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CN", ket: null, draft: "CN" });
  });

  it("invalid external text preserves valid canvas and remains a visible draft", async () => {
    const { workspace, lease } = await mounted("CC", async () => { throw new Error("invalid"); });
    lease.dispose();
    const saved = workspace.getSnapshot().ket;
    workspace.setSmiles("CC(");
    await Promise.resolve();
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CC", ket: saved, draft: "CC(" });
    expect(workspace.getSnapshot().draftError).toContain("无效");
  });

  it("accepts a pending external write across destination mounting and fences it after an edit", async () => {
    let release!: (smiles: string) => void;
    const workspace = new StructureWorkspace("CC", () => new Promise((resolve) => { release = resolve; }));
    workspace.setSmiles("CO");
    const fixture = editorFixture();
    const lease = workspace.mountEditor();
    await lease.initialize(fixture.editor);
    release("CO");
    await Promise.resolve();
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "CO", ket: null, draft: "CO" });
    lease.dispose();
    const next = workspace.mountEditor();
    await next.initialize(fixture.editor);
    workspace.setSmiles("CN");
    fixture.edit("CCC");
    release("CN");
    await Promise.resolve();
    expect(workspace.getSnapshot().smiles).toBe("CO");
    await workspace.saveSnapshot();
    expect(workspace.getSnapshot().smiles).toBe("CCC");
    next.dispose();
  });

  it("expires pending exports and their timeout timers on disposal", async () => {
    vi.useFakeTimers();
    const { workspace, editor, lease } = await mounted();
    vi.mocked(editor.getKet).mockImplementation(() => new Promise(() => {}));
    const pending = workspace.saveSnapshot();
    lease.dispose();
    expect((await pending).status).toBe("failed");
    expect(vi.getTimerCount()).toBe(0);
  });

  it("retires a timed-out write before later input can reuse its SDK instance", async () => {
    vi.useFakeTimers();
    const { workspace, editor, lease, listeners } = await mounted();
    const previous = workspace.getSnapshot();
    const old = workspace.getEditor()!;
    vi.mocked(editor.setMolecule).mockImplementationOnce(() => new Promise(() => {}));
    const pending = expect(old.setMolecule("CO")).rejects.toMatchObject({ name: "TimeoutError" });
    await vi.advanceTimersByTimeAsync(8000);
    await pending;
    expect(workspace.getSnapshot()).toMatchObject({ smiles: previous.smiles, ket: previous.ket, mountKey: previous.mountKey + 1 });
    expect(listeners.size).toBe(0);
    await expect(old.setMolecule("CN")).rejects.toMatchObject({ name: "AbortError" });
    lease.dispose();
  });

  it("keeps one subscription through ten mount/unmount cycles", async () => {
    const workspace = new StructureWorkspace("CC");
    const { editor, listeners } = editorFixture();
    for (let cycle = 0; cycle < 10; ++cycle) {
      const lease = workspace.mountEditor();
      await lease.initialize(editor);
      expect(listeners.size).toBe(1);
      lease.dispose();
      expect(listeners.size).toBe(0);
    }
  });

  it("protects polymer end groups on the shared consumer path", async () => {
    const { workspace, editor, lease } = await mounted("*CC*", async () => "CC");
    vi.mocked(editor.getSmiles).mockResolvedValue("CC");
    expect(await workspace.getCurrentSmiles()).toBe("*CC*");
    lease.dispose();
  });

  it("falls back from rejected KET to SMILES and retains a notice", async () => {
    const { workspace, lease } = await mounted();
    lease.dispose();
    const fixture = editorFixture();
    const set = fixture.editor.setMolecule;
    fixture.editor.setMolecule = vi.fn(async (value) => {
      if (value.startsWith("{")) throw new Error("unsupported KET");
      await set(value);
    });
    const next = workspace.mountEditor();
    await next.initialize(fixture.editor);
    expect(workspace.getSnapshot().status).toBe("ready");
    expect(workspace.getSnapshot().notice).toContain("布局恢复失败");
    expect(await fixture.editor.getSmiles()).toBe("CC");
    next.dispose();
  });

  it("leaves the snapshot and draft intact when both restoration formats fail", async () => {
    const { workspace, lease } = await mounted();
    lease.dispose();
    const previous = workspace.getSnapshot().ket;
    workspace.setDraft("CC(", "invalid");
    const fixture = editorFixture();
    fixture.editor.setMolecule = vi.fn().mockRejectedValue(new Error("load failed"));
    const next = workspace.mountEditor();
    await next.initialize(fixture.editor);
    expect(workspace.getSnapshot()).toMatchObject({ status: "error", ket: previous, draft: "CC(" });
    next.dispose();
  });

  it("initialization after disposal cannot register listeners or mark a new owner ready", async () => {
    const workspace = new StructureWorkspace("CC");
    const fixture = editorFixture();
    let release!: () => void;
    fixture.editor.settle = () => new Promise((resolve) => { release = resolve; });
    const lease = workspace.mountEditor();
    const pending = lease.initialize(fixture.editor);
    await Promise.resolve(); await Promise.resolve();
    lease.dispose();
    release();
    await pending;
    expect(workspace.getSnapshot().status).toBe("unmounted");
    expect(fixture.listeners.size).toBe(0);
  });

  it("removes the exact adapter change handler on unsubscribe", () => {
    const handlers = new Set<() => void>();
    const adapter = createKetcherAdapter({ getSmiles: async () => "", changeEvent: {
      add: (handler) => handlers.add(handler), remove: (handler) => handlers.delete(handler)
    } });
    const listener = vi.fn();
    const off = adapter.subscribeChange(listener);
    handlers.forEach((handler) => handler());
    off();
    handlers.forEach((handler) => handler());
    expect(listener).toHaveBeenCalledOnce();
    expect(handlers.size).toBe(0);
  });

  it("uses explicit Molfile formats and rejects non-SMILES serializer output", async () => {
    const raw = {
      getSmiles: vi.fn(async () => "CC"),
      getMolfile: vi.fn(async () => "V2000 molfile")
    };
    const editor = createKetcherAdapter(raw);
    expect(await editor.getMolfile()).toBe("V2000 molfile");
    expect(raw.getMolfile).toHaveBeenCalledWith("v2000");
    raw.getMolfile.mockRejectedValueOnce(new Error("too many atoms")).mockResolvedValueOnce("V3000 molfile");
    expect(await editor.getMolfile()).toBe("V3000 molfile");
    expect(raw.getMolfile).toHaveBeenLastCalledWith("v3000");
    raw.getSmiles.mockResolvedValueOnce("header\n  1  0 V2000\nM END");
    await expect(editor.getSmiles()).rejects.toThrow("未返回有效的 SMILES");
    raw.getSmiles.mockResolvedValueOnce('{"root":{"nodes":[]}}');
    await expect(editor.getSmiles()).rejects.toThrow("未返回有效的 SMILES");
  });
});

describe('personal library snapshots', () => {
  it('fences draft and canvas writes while strict capture validates its fixed revision', async () => {
    const releases: (() => void)[] = [];
    const { workspace, edit, lease } = await mounted('CC', async value => {
      await new Promise<void>(resolve => { releases.push(resolve); });
      return value;
    });
    const oldHandle = workspace.getEditor()!;
    workspace.setSmiles('CC');
    const capturing = workspace.captureDocument();
    await vi.waitFor(() => expect(releases).toHaveLength(2));
    // An older external validator resolving during capture is also fenced.
    releases.shift()!();
    await Promise.resolve();
    expect(workspace.getSnapshot().documentBusy).toBe(true);
    expect(() => workspace.setDraft('N(', 'invalid')).toThrow('正在保存或恢复');
    expect(() => workspace.setSmiles('CO')).toThrow('正在保存或恢复');
    expect(() => workspace.commitSmiles('CO')).toThrow('正在保存或恢复');
    expect(() => workspace.beginMutation()).toThrow('正在保存或恢复');
    await expect(oldHandle.setMolecule('CO')).rejects.toThrow('正在保存或恢复');
    // Change notifications from an already-started SDK edit remain visible.
    edit('NN', 8);
    releases.shift()!();
    await vi.waitFor(() => expect(releases).toHaveLength(1));
    releases.shift()!();
    const document = await capturing;
    expect(document.smiles).toBe('NN');
    expect(JSON.parse(document.ket).mol0.atoms[0].location[0]).toBe(8);
    expect(workspace.getSnapshot()).toMatchObject({ smiles: 'NN', draft: 'NN', documentBusy: false });
    // Naming/uploading a captured snapshot does not lock further editing.
    workspace.setDraft('CO(');
    expect(workspace.getSnapshot().draft).toBe('CO(');
    expect(document.smiles).toBe('NN');
    lease.dispose();
  });

  it('releases the capture fence on validation failure and preserves subsequent drafts', async () => {
    let fail!: (error: Error) => void;
    const { workspace, lease } = await mounted('CC', () => new Promise((_resolve, reject) => { fail = reject; }));
    const capturing = workspace.captureDocument();
    const rejected = expect(capturing).rejects.toThrow('validation unavailable');
    await vi.waitFor(() => expect(fail).toBeTypeOf('function'));
    fail(new Error('validation unavailable'));
    await rejected;
    expect(workspace.getSnapshot()).toMatchObject({ smiles: 'CC', draft: 'CC', documentBusy: false });
    workspace.setDraft('N(', 'invalid');
    expect(workspace.getSnapshot()).toMatchObject({ draft: 'N(', draftError: 'invalid' });
    lease.dispose();
  });

  it('fences draft changes from the start of a delayed restore backup', async () => {
    const { workspace, editor, lease } = await mounted('CC');
    const original = await workspace.captureDocument();
    let release!: (document: string) => void;
    vi.mocked(editor.getKet).mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
    const restoring = workspace.restoreDocument({ ...original, smiles: 'NN', ket: ket('NN') });
    expect(workspace.getSnapshot().documentBusy).toBe(true);
    expect(() => workspace.setDraft('CO(', 'new draft')).toThrow('正在保存或恢复');
    await vi.waitFor(() => expect(release).toBeTypeOf('function'));
    release(original.ket);
    await restoring;
    expect(workspace.getSnapshot()).toMatchObject({ smiles: 'NN', draft: 'NN', documentBusy: false });
    lease.dispose();
  });

  it('retires a timed-out restore and keeps the original invalid draft and geometry', async () => {
    vi.useFakeTimers();
    const { workspace, editor, lease } = await mounted('CC');
    const original = await workspace.captureDocument();
    workspace.setDraft('N(', 'invalid');
    let release!: () => void;
    vi.mocked(editor.setMolecule).mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
    const pending = workspace.restoreDocument({ ...original, smiles: 'NN', ket: ket('NN', 12) });
    const rejected = expect(pending).rejects.toMatchObject({ name: 'TimeoutError' });
    await vi.advanceTimersByTimeAsync(8001);
    await rejected;
    expect(workspace.getSnapshot()).toMatchObject({ smiles: 'CC', ket: original.ket, draft: 'N(', draftError: 'invalid', status: 'loading', documentBusy: false });
    release(); await Promise.resolve();
    expect(workspace.getSnapshot().smiles).toBe('CC');
    lease.dispose();
  });

  it('captures immutable complete drawings, including layout-only edits', async () => {
    const { workspace, edit, lease } = await mounted('CC');
    const a = await workspace.captureDocument();
    workspace.markRecorded(a);
    expect(workspace.hasUnrecordedChanges()).toBe(false);
    edit('CC', 9, 'candidate annotation');
    expect(workspace.hasUnrecordedChanges()).toBe(true);
    const b = await workspace.captureDocument();
    expect(JSON.parse(b.ket).mol0.atoms[0].location[0]).toBe(9);
    expect(JSON.parse(b.ket).mol0.atoms[0].selected).toBeUndefined();
    expect(JSON.parse(a.ket).mol0.atoms[0].location[0]).toBe(1);
    await workspace.restoreDocument(a);
    expect(workspace.getSnapshot().ket).toBe(a.ket);
    expect(workspace.hasUnrecordedChanges()).toBe(false);
    lease.dispose();
  });

  it('rejects invalid drafts, export failures and wildcard/source conflicts without saving old values', async () => {
    const { workspace, editor, edit, lease } = await mounted('*CC*');
    workspace.setDraft('CC(', 'invalid');
    await expect(workspace.captureDocument()).rejects.toThrow('修正');
    workspace.setDraft('*CC*');
    vi.mocked(editor.getKet).mockRejectedValueOnce(new Error('offline'));
    await expect(workspace.captureDocument()).rejects.toThrow('offline');
    edit('CO');
    await expect(workspace.captureDocument()).rejects.toThrow('连接点');
    expect(workspace.getSnapshot().smiles).toBe('*CC*');
    lease.dispose();
  });

  it('rolls failed restoration back with the original invalid text draft', async () => {
    const { workspace, editor, lease } = await mounted('CC');
    const original = await workspace.captureDocument();
    workspace.setDraft('N(', 'invalid');
    vi.mocked(editor.setMolecule).mockRejectedValueOnce(new Error('bad KET'));
    await expect(workspace.restoreDocument({ ...original, smiles: 'NN', ket: ket('NN', 7) })).rejects.toThrow('bad KET');
    expect(workspace.getSnapshot()).toMatchObject({ smiles: 'CC', ket: original.ket, draft: 'N(', draftError: 'invalid', status: 'loading' });
    lease.dispose();
  });

  it('rejects chemically inconsistent records and fences concurrent writes during restore', async () => {
    const { workspace, editor, lease } = await mounted('CC');
    const original = await workspace.captureDocument();
    const oldHandle = workspace.getEditor()!;
    let complete!: () => void;
    const originalSet = editor.setMolecule;
    vi.mocked(editor.setMolecule).mockImplementationOnce(async source => { await new Promise<void>(resolve => { complete = resolve; }); await originalSet(source); });
    const restoring = workspace.restoreDocument({ ...original, smiles: 'NN', ket: ket('NN') });
    await vi.waitFor(() => expect(complete).toBeTypeOf('function'));
    expect(workspace.getSnapshot().documentBusy).toBe(true);
    expect(() => workspace.setDraft('C(', 'invalid')).toThrow('正在保存或恢复');
    expect(() => workspace.commitSmiles('CO')).toThrow('正在保存或恢复');
    expect(() => workspace.beginMutation()).toThrow('正在保存或恢复');
    await expect(oldHandle.setMolecule('CO')).rejects.toThrow('正在保存或恢复');
    complete();
    await restoring;
    expect(workspace.getSnapshot().smiles).toBe('NN');
    await expect(workspace.restoreDocument({ ...original, smiles: 'CO', ket: ket('CC') })).rejects.toThrow('不一致');
    expect(workspace.getSnapshot().smiles).toBe('NN');
    lease.dispose();
  });
});
