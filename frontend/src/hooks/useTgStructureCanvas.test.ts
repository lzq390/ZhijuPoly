// @vitest-environment jsdom
import { structureFixture } from "../test/structureFixture";
import { StructureWorkspace } from "../structure/workspace";
import { createKetcherAdapter } from "../structure/editor";
import { retireSession } from "../auth/session";

import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { StructureWorkspaceContext } from "../types";
import {
  adoptKetcherPng,
  isProtectedCanvasConsistent,
  isEmptyKetcherDocument,
  normalizeTgCanvasImage,
  shouldAdoptEditorSmiles,
  stripKetcherSelectedFields,
  useTgStructureCanvas,
  wildcardCount
} from "./useTgStructureCanvas";

const apiMocks = vi.hoisted(() => ({
  standardizeSmiles: vi.fn(),
  recognizeStructureImage: vi.fn()
}));

vi.mock("../services/api", () => apiMocks);

beforeEach(() => {
  apiMocks.standardizeSmiles.mockReset().mockImplementation(async ({ smiles }: { smiles: string }) => ({
    input_smiles: smiles,
    standardized_smiles: smiles
  }));
  apiMocks.recognizeStructureImage.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("Tg structure canvas wildcard protection", () => {
  it("captures the freshly typed draft before its debounce and rejects invalid replacements", async () => {
    let smiles = 'CC';
    const workspace = new StructureWorkspace('CC');
    const lease = workspace.mountEditor();
    await lease.initialize({
      getSmiles: async () => smiles,
      getKet: async () => JSON.stringify({ root: { nodes: [{ $ref: 'mol0' }] }, mol0: { atoms: [{ label: 'C' }] } }),
      getMolfile: async () => '', setMolecule: async value => { smiles = value; }, clear: async () => { smiles = ''; },
      subscribeChange: () => () => {}, settle: async () => {}, generateImage: async () => new Blob()
    });
    const structure = { workspace, smiles: 'CC', setSmiles: workspace.setSmiles, getCurrentSmiles: workspace.getCurrentSmiles };
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));
    act(() => result.current.updateSmilesDraft('CCN'));
    await act(async () => { expect((await result.current.captureDocument()).smiles).toBe('CCN'); });
    apiMocks.standardizeSmiles.mockRejectedValueOnce(new Error('invalid smiles'));
    act(() => result.current.updateSmilesDraft('C('));
    await act(async () => { await expect(result.current.captureDocument()).rejects.toThrow('修正'); });
    expect(workspace.getSnapshot()).toMatchObject({ smiles: 'CCN', draft: 'C(' });
    unmount(); lease.dispose();
  });

  it("rejects draft edits during strict capture before changing local input or its sync queue", async () => {
    let release!: () => void;
    const workspace = new StructureWorkspace('CC', async value => {
      await new Promise<void>(resolve => { release = resolve; });
      return value;
    });
    const setMolecule = vi.fn(async () => {});
    const lease = workspace.mountEditor();
    await lease.initialize({
      getSmiles: async () => 'CC',
      getKet: async () => JSON.stringify({ root: { nodes: [{ $ref: 'mol0' }] }, mol0: { atoms: [{ label: 'C' }] } }),
      getMolfile: async () => '', setMolecule, clear: async () => {},
      subscribeChange: () => () => {}, settle: async () => {}, generateImage: async () => new Blob()
    });
    const structure = { workspace, smiles: 'CC', setSmiles: workspace.setSmiles, getCurrentSmiles: workspace.getCurrentSmiles };
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));
    let capturing!: Promise<unknown>;
    await act(async () => { capturing = result.current.captureDocument(); });
    expect(workspace.getSnapshot().documentBusy).toBe(true);
    act(() => { expect(() => result.current.updateSmilesDraft('N(')).toThrow('正在保存或恢复'); });
    expect(result.current.smilesDraft).toBe('CC');
    expect(workspace.getSnapshot().draft).toBe('CC');
    await act(async () => { release(); await capturing; });
    expect(workspace.getSnapshot().documentBusy).toBe(false);
    expect(apiMocks.standardizeSmiles).not.toHaveBeenCalled();
    expect(setMolecule).toHaveBeenCalledTimes(1);
    act(() => result.current.updateSmilesDraft('N('));
    expect(result.current.smilesDraft).toBe('N(');
    unmount(); lease.dispose();
  });

  function textStructure(smiles: string) {
    return structureFixture(smiles);
  }

  it("does not create a private Blob URL from a late image decoding fallback", async () => {
    let reject!: (reason: Error) => void;
    vi.stubGlobal("createImageBitmap", vi.fn(() => new Promise((_resolve, fail) => { reject = fail; })));
    const create = vi.fn();
    vi.stubGlobal("URL", { createObjectURL: create, revokeObjectURL: vi.fn() });
    const pending = normalizeTgCanvasImage(new Blob(["account-a-private-image"]));
    retireSession();
    reject(new Error("bitmap decoding is unavailable"));
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    expect(create).not.toHaveBeenCalled();
  });

  it("does not standardize account A's input when its local snapshot finishes after a switch", async () => {
    const structure = textStructure("account-a-private-input");
    let complete!: (value: { status: "saved" }) => void;
    const save = vi.spyOn(structure.workspace, "saveSnapshot").mockImplementationOnce(() => new Promise(resolve => { complete = resolve; }));
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));
    let pending!: Promise<string>;
    await act(async () => { pending = result.current.resolveSmilesForSearch(); });
    expect(save).toHaveBeenCalledOnce();
    retireSession();
    await act(async () => { complete({ status: "saved" }); expect(await pending).toBe(""); });
    expect(apiMocks.standardizeSmiles).not.toHaveBeenCalled();
    unmount();
  });

  it("leaves an incoming loading canvas without attempting to import its pending draft", async () => {
    const structure = textStructure("CC");
    const lease = structure.workspace.mountEditor();
    structure.workspace.setDraft("CO");
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));
    await act(async () => expect((await result.current.syncBeforeLeave()).status).toBe("saved"));
    expect(apiMocks.standardizeSmiles).not.toHaveBeenCalled();
    expect(structure.workspace.getSnapshot()).toMatchObject({ smiles: "CC", draft: "CO", status: "loading", mountKey: 0 });
    unmount();
    lease.dispose();
  });

  it("does not start a navigation snapshot after cancellation while its shared draft finishes normally", async () => {
    let release!: (value: { standardized_smiles: string }) => void;
    apiMocks.standardizeSmiles.mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
    const structure = textStructure("CC");
    const save = vi.spyOn(structure.workspace, "saveForNavigation");
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));
    act(() => result.current.updateSmilesDraft("CO"));
    const controller = new AbortController();
    let navigation!: ReturnType<typeof result.current.syncBeforeLeave>;
    await act(async () => { navigation = result.current.syncBeforeLeave(controller.signal); });
    controller.abort();
    await act(async () => {
      release({ standardized_smiles: "CO" });
      expect((await navigation).status).toBe("failed");
    });
    expect(save).not.toHaveBeenCalled();
    expect(structure.workspace.getSnapshot()).toMatchObject({ smiles: "CO", draft: "CO", notice: null });
    unmount();
  });

  it("marks an externally validated draft as synced even when its text did not change", async () => {
    const structure = textStructure("CC");
    structure.workspace.setDraft("CO");
    const onStructureChanged = vi.fn();
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged }));
    expect(result.current.smilesDraftState).toBe("pending");
    await act(async () => { structure.workspace.setSmiles("CO"); });
    expect(result.current.smilesDraft).toBe("CO");
    expect(result.current.smilesDraftState).toBe("synced");
    expect(onStructureChanged).toHaveBeenCalledOnce();
    unmount();
  });

  it("does not apply a validation result after the accepted document has changed", async () => {
    let complete!: (value: { input_smiles: string; standardized_smiles: string }) => void;
    apiMocks.standardizeSmiles.mockImplementationOnce(() => new Promise((resolve) => { complete = resolve; }));
    const structure = textStructure("CC");
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));
    let pending!: ReturnType<typeof result.current.applyTextStructure>;
    await act(async () => { pending = result.current.applyTextStructure("CO"); });
    await act(async () => { structure.workspace.commitSmiles("CN"); });
    await act(async () => {
      complete({ input_smiles: "CO", standardized_smiles: "CO" });
      expect((await pending).applied).toBe(false);
    });
    expect(structure.workspace.getSnapshot().smiles).toBe("CN");
    unmount();
  });

  it("navigation waits for clear even while its rollback snapshot is still being captured", async () => {
    let smiles = "CC";
    const ket = () => JSON.stringify({ root: { nodes: smiles ? [{ $ref: "mol0" }] : [] }, mol0: { atoms: smiles ? [{}] : [] } });
    const change = new Set<() => void>();
    const ketcher = {
      getSmiles: async () => smiles,
      getKet: vi.fn(async () => ket()),
      getMolfile: async () => "",
      setMolecule: async (source: string) => { smiles = source; },
      clear: async () => { smiles = ""; change.forEach((listener) => listener()); },
      changeEvent: { add: (listener: () => void) => change.add(listener), remove: (listener: () => void) => change.delete(listener) }
    };
    const workspace = new StructureWorkspace("CC");
    const lease = workspace.mountEditor();
    await lease.initialize({ ...createKetcherAdapter(ketcher), settle: async () => {} });
    await workspace.saveSnapshot();
    const structure = { workspace, smiles: "CC", setSmiles: workspace.setSmiles, getCurrentSmiles: workspace.getCurrentSmiles };
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));
    const before = ket();
    let release!: (value: string) => void;
    ketcher.getKet.mockImplementationOnce(() => new Promise((resolve) => { release = resolve; }));
    let clearing!: Promise<boolean>;
    let saved = false;
    let leaving!: ReturnType<typeof result.current.syncBeforeLeave>;
    await act(async () => {
      clearing = result.current.clearCanvas();
      leaving = result.current.syncBeforeLeave().then((value) => { saved = true; return value; });
      await Promise.resolve();
    });
    expect(saved).toBe(false);
    await act(async () => {
      release(before);
      expect(await clearing).toBe(true);
      expect((await leaving).status).toBe("saved");
    });
    expect(workspace.getSnapshot()).toMatchObject({ smiles: "", draft: "" });
    unmount();
    lease.dispose();
  });

  it("空结构校验失败不启动翻转锁或等待视觉定时器", async () => {
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure: textStructure(""), onStructureChanged: vi.fn() }));
    await act(async () => expect(await result.current.toggle3D()).toBe(false));
    expect(result.current.isFlipping).toBe(false);
    expect(result.current.isFlipped).toBe(false);
    expect(result.current.flipMotion.locked.current).toBe(false);
    unmount();
  });

  it("空画板切换 3D 时以错误语气说明原因，开始输入 SMILES 后这条提示消失", async () => {
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure: textStructure(""), onStructureChanged: vi.fn() }));
    await act(async () => { await result.current.toggle3D(); });
    expect(result.current.feedback).toBe("请先绘制或导入聚合物结构。");
    expect(result.current.feedbackTone).toBe("error");

    act(() => result.current.updateSmilesDraft("*CC*"));
    expect(result.current.feedback).toBeNull();
    expect(result.current.feedbackTone).toBeNull();

    // Plain messages keep the default tone.
    act(() => result.current.setFeedback("结构已加载到 2D 画布。"));
    expect(result.current.feedbackTone).toBe("info");
    unmount();
  });

  it("准备结构期间拒绝重复翻转，校验完成后才启动视觉锁", async () => {
    let complete!: (value: { input_smiles: string; standardized_smiles: string }) => void;
    apiMocks.standardizeSmiles.mockImplementationOnce(() => new Promise((resolve) => { complete = resolve; }));
    const structure = textStructure("CC");
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));
    act(() => result.current.updateSmilesDraft("CO"));
    let first!: Promise<boolean>;
    act(() => { first = result.current.toggle3D(); });
    await act(async () => expect(await result.current.toggle3D()).toBe(false));
    expect(result.current.isFlipping).toBe(true);
    expect(result.current.flipMotion.busy).toBe(false);
    await act(async () => {
      complete({ input_smiles: "CO", standardized_smiles: "CO" });
      expect(await first).toBe(true);
    });
    expect(apiMocks.standardizeSmiles).toHaveBeenCalledOnce();
    expect(result.current.isFlipped).toBe(true);
    expect(result.current.flipMotion.busy).toBe(true);
    unmount();
  });

  it("准备过程中卸载不会在离页后启动翻转", async () => {
    let complete!: (value: { input_smiles: string; standardized_smiles: string }) => void;
    apiMocks.standardizeSmiles.mockImplementationOnce(() => new Promise((resolve) => { complete = resolve; }));
    const structure = textStructure("CC");
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));
    act(() => result.current.updateSmilesDraft("CO"));
    let pending!: Promise<boolean>;
    act(() => { pending = result.current.toggle3D(); });
    await act(async () => {});
    unmount();
    await act(async () => {
      complete({ input_smiles: "CO", standardized_smiles: "CO" });
      expect(await pending).toBe(false);
    });
    expect(result.current.flipMotion.locked.current).toBe(false);
  });

  it("adopts a valid PNG Blob-like value from a different iframe realm", async () => {
    const bytes = Uint8Array.from([
      0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00
    ]);
    const iframeBlob = {
      size: bytes.byteLength,
      type: "image/png",
      arrayBuffer: vi.fn(async () => bytes.buffer.slice(0))
    };

    expect(iframeBlob instanceof Blob).toBe(false);
    const adopted = await adoptKetcherPng(iframeBlob);

    expect(adopted).toBeInstanceOf(Blob);
    expect(adopted.type).toBe("image/png");
    expect(adopted.size).toBe(bytes.byteLength);
    expect(iframeBlob.arrayBuffer).toHaveBeenCalledOnce();
  });

  it("counts polymer end groups and rejects a Ketcher value that loses them", () => {
    expect(wildcardCount("*CC(*)C*")).toBe(3);
    expect(shouldAdoptEditorSmiles("*CC*", "CCC")).toBe(false);
  });

  it("accepts editor SMILES when wildcard preservation is reliable", () => {
    expect(shouldAdoptEditorSmiles("*CC*", "*C(C)*")).toBe(true);
    expect(shouldAdoptEditorSmiles("CC", "CCC")).toBe(true);
    expect(shouldAdoptEditorSmiles("CC", "")).toBe(false);
  });

  it("treats an exact endpoint-stripped Ketcher representation as synchronized", () => {
    expect(isProtectedCanvasConsistent("*CC*", "CC")).toBe(true);
    expect(isProtectedCanvasConsistent("*CC*", "CCC")).toBe(false);
    expect(isProtectedCanvasConsistent("CC", "CCC")).toBe(false);
    expect(isProtectedCanvasConsistent("", "")).toBe(true);
  });

  it("restores the original Ketcher snapshot when loading a new structure fails", async () => {
    const setMolecule = vi.fn(async (source: string) => {
      if (source !== "old-molfile") throw new Error("Ketcher rejected structure");
    });
    const ketcher = {
      clear: vi.fn().mockResolvedValue(undefined),
      getSmiles: vi.fn().mockResolvedValue("*CC*"),
      getMolfile: vi.fn().mockResolvedValue("old-molfile"),
      setMolecule
    };
    const frameWindow = {
      ketcher,
      Event,
      dispatchEvent: vi.fn(),
      scrollTo: vi.fn()
    };
    const structure = structureFixture("*CC*", ketcher);
    const onStructureChanged = vi.fn();
    const { result } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged }));

    let loaded = true;
    await act(async () => {
      loaded = await result.current.loadStructure("*CO*");
    });

    expect(loaded).toBe(false);
    expect(setMolecule).toHaveBeenCalledWith("*CO*");
    expect(setMolecule).toHaveBeenCalledWith("CO");
    expect(setMolecule).toHaveBeenLastCalledWith("old-molfile");
    expect(structure.workspace.commitSmiles).toHaveBeenCalledWith("*CC*");
    expect(onStructureChanged).not.toHaveBeenCalled();
  });

  it("loads a layout molfile first and falls back to the SMILES when Ketcher rejects it", async () => {
    const calls: string[] = [];
    const setMolecule = vi.fn(async (source: string) => {
      calls.push(source);
      if (source === "broken-layout") throw new Error("Ketcher rejected molfile");
    });
    const ketcher = {
      clear: vi.fn().mockResolvedValue(undefined),
      getSmiles: vi.fn().mockResolvedValue("*CO*"),
      getMolfile: vi.fn().mockResolvedValue("old-molfile"),
      setMolecule
    };
    const structure = structureFixture("*CC*", ketcher);
    const { result } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));

    let loaded = false;
    await act(async () => {
      loaded = await result.current.loadStructure("*CO*", { molfile: "layout-molfile" });
    });
    expect(loaded).toBe(true);
    expect(calls).toEqual(["layout-molfile"]);

    calls.length = 0;
    await act(async () => {
      loaded = await result.current.loadStructure("*CO*", { molfile: "broken-layout" });
    });
    expect(loaded).toBe(true);
    expect(calls).toEqual(["broken-layout", "*CO*"]);
  });

  it("removes only selected flags and recognizes an empty KET document", () => {
    const cleaned = stripKetcherSelectedFields({
      selected: true,
      root: {
        nodes: [{ selected: false, type: "molecule", data: { selected: true, charge: 1 } }],
        connections: []
      },
      highlight: true
    });

    expect(JSON.stringify(cleaned)).not.toContain("selected");
    expect(cleaned).toMatchObject({ root: { nodes: [{ data: { charge: 1 } }] }, highlight: true });
    expect(isEmptyKetcherDocument({ root: { nodes: [], connections: [] } })).toBe(true);
    expect(isEmptyKetcherDocument({ root: { nodes: [{ type: "molecule" }], connections: [] } })).toBe(false);
  });

  it("renders a white PNG from cleaned KET and reuses the one-entry cache", async () => {
    const getKet = vi.fn().mockResolvedValue(JSON.stringify({
      root: { nodes: [{ type: "molecule", selected: true }], connections: [] }
    }));
    const pngBytes = Uint8Array.from([
      0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00
    ]);
    const generateImage = vi.fn().mockResolvedValue({
      size: pngBytes.byteLength,
      type: "image/png",
      arrayBuffer: vi.fn(async () => pngBytes.buffer.slice(0))
    });
    const bitmapClose = vi.fn();
    vi.stubGlobal("createImageBitmap", vi.fn().mockResolvedValue({
      width: 120,
      height: 60,
      close: bitmapClose
    }));
    const drawImage = vi.fn();
    const fillRect = vi.fn();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
      fillStyle: "",
      fillRect,
      drawImage
    } as unknown as CanvasRenderingContext2D);
    vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation((callback) => {
      callback(new Blob(["normalized"], { type: "image/png" }));
    });
    const frameWindow = {
      ketcher: { getSmiles: vi.fn().mockResolvedValue("CC"), getKet, generateImage },
      Event,
      dispatchEvent: vi.fn(),
      scrollTo: vi.fn()
    };
    const structure = structureFixture("CC", frameWindow.ketcher);
    const { result } = renderHook(() => useTgStructureCanvas({
      structure,
      onStructureChanged: vi.fn()
    }));

    let first: Blob | null = null;
    let second: Blob | null = null;
    await act(async () => {
      first = await result.current.captureCanvasImage();
      second = await result.current.captureCanvasImage();
    });

    expect(first).toBe(second);
    expect(getKet).toHaveBeenCalledTimes(2);
    expect(generateImage).toHaveBeenCalledTimes(1);
    expect(generateImage.mock.calls[0][0]).not.toContain("selected");
    expect(generateImage.mock.calls[0][1]).toEqual({
      outputFormat: "png",
      backgroundColor: "255, 255, 255",
      "image-resolution": 144
    });
    expect(fillRect).toHaveBeenCalled();
    expect(drawImage).toHaveBeenCalled();
    expect(bitmapClose).toHaveBeenCalledOnce();
  });

  it("retries a transiently empty KET before deciding that the populated canvas is empty", async () => {
    const emptyKet = JSON.stringify({ root: { nodes: [], connections: [] } });
    const populatedKet = JSON.stringify({
      root: { nodes: [{ type: "molecule", selected: true }], connections: [] }
    });
    const getKet = vi.fn()
      .mockResolvedValueOnce(emptyKet)
      .mockResolvedValue(populatedKet);
    const pngBytes = Uint8Array.from([
      0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00
    ]);
    const generateImage = vi.fn().mockResolvedValue({
      size: pngBytes.byteLength,
      type: "image/png",
      arrayBuffer: vi.fn(async () => pngBytes.buffer.slice(0))
    });
    vi.stubGlobal("createImageBitmap", vi.fn().mockResolvedValue({
      width: 120,
      height: 60,
      close: vi.fn()
    }));
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
      fillStyle: "",
      fillRect: vi.fn(),
      drawImage: vi.fn()
    } as unknown as CanvasRenderingContext2D);
    vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation((callback) => {
      callback(new Blob(["normalized"], { type: "image/png" }));
    });
    const frameWindow = {
      ketcher: { getSmiles: vi.fn().mockResolvedValue("CC"), getKet, generateImage },
      Event,
      dispatchEvent: vi.fn(),
      scrollTo: vi.fn()
    };
    const structure = structureFixture("CC", frameWindow.ketcher);
    const { result } = renderHook(() => useTgStructureCanvas({
      structure,
      onStructureChanged: vi.fn()
    }));

    let image: Blob | null = null;
    await act(async () => {
      image = await result.current.captureCanvasImage();
    });

    expect(image).toBeInstanceOf(Blob);
    expect(getKet).toHaveBeenCalledTimes(2);
    expect(generateImage).toHaveBeenCalledOnce();
    expect(generateImage.mock.calls[0][0]).toContain("molecule");
    expect(generateImage.mock.calls[0][0]).not.toContain("selected");
  });

  it("renders a populated canvas from its local Molfile when KET remains transiently empty", async () => {
    const emptyKet = JSON.stringify({ root: { nodes: [], connections: [] } });
    const molfile = [
      "fallback",
      "  Ketcher",
      "",
      "  2  1  0  0  0  0            999 V2000",
      "    0.0000    0.0000    0.0000 C   0  0  0  0  0  0  0  0  0  0  0  0",
      "    1.0000    0.0000    0.0000 C   0  0  0  0  0  0  0  0  0  0  0  0",
      "  1  2  1  0  0  0  0",
      "M  END"
    ].join("\n");
    const getKet = vi.fn().mockResolvedValue(emptyKet);
    const pngBytes = Uint8Array.from([
      0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00
    ]);
    const generateImage = vi.fn().mockResolvedValue({
      size: pngBytes.byteLength,
      type: "image/png",
      arrayBuffer: vi.fn(async () => pngBytes.buffer.slice(0))
    });
    vi.stubGlobal("createImageBitmap", vi.fn().mockResolvedValue({
      width: 120,
      height: 60,
      close: vi.fn()
    }));
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
      fillStyle: "",
      fillRect: vi.fn(),
      drawImage: vi.fn()
    } as unknown as CanvasRenderingContext2D);
    vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation((callback) => {
      callback(new Blob(["normalized"], { type: "image/png" }));
    });
    const getMolfile = vi.fn().mockResolvedValue(molfile);
    const frameWindow = {
      ketcher: {
        getSmiles: vi.fn().mockResolvedValue("CC"),
        getMolfile,
        getKet,
        generateImage
      },
      Event,
      dispatchEvent: vi.fn(),
      scrollTo: vi.fn()
    };
    const structure = structureFixture("CC", frameWindow.ketcher);
    const { result } = renderHook(() => useTgStructureCanvas({
      structure,
      onStructureChanged: vi.fn()
    }));

    let image: Blob | null = null;
    await act(async () => {
      image = await result.current.captureCanvasImage();
    });

    expect(image).toBeInstanceOf(Blob);
    expect(getKet.mock.calls.length).toBeGreaterThan(1);
    expect(getMolfile).toHaveBeenCalledOnce();
    expect(generateImage).toHaveBeenCalledWith(molfile, expect.objectContaining({ outputFormat: "png" }));
  });

  it("does not render a genuinely empty canvas", async () => {
    const generateImage = vi.fn();
    const getKet = vi.fn().mockResolvedValue(JSON.stringify({ root: { nodes: [], connections: [] } }));
    const ketcher = {
      getSmiles: vi.fn().mockResolvedValue(""),
      getKet,
      generateImage
    };
    const frameWindow = { ketcher, Event, dispatchEvent: vi.fn(), scrollTo: vi.fn() };
    const structure = structureFixture("", ketcher);
    const { result } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));

    await expect(result.current.captureCanvasImage()).resolves.toBeNull();
    expect(generateImage).not.toHaveBeenCalled();
  });

  it("canonicalizes equivalent SMILES before marking the canvas dirty", async () => {
    const ketcher = { getSmiles: vi.fn().mockResolvedValue("CCO") };
    const frameWindow = { ketcher, Event, dispatchEvent: vi.fn(), scrollTo: vi.fn() };
    const structure = structureFixture("C(C)O", ketcher);
    apiMocks.standardizeSmiles.mockResolvedValue({
      input_smiles: "CCO",
      standardized_smiles: "CCO"
    });
    const { result } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));

    await expect(result.current.peekCanvasState()).resolves.toMatchObject({ canvasDirty: false });
    expect(apiMocks.standardizeSmiles).toHaveBeenCalledTimes(2);
  });

  it("marks the canvas dirty when Ketcher state cannot be read", async () => {
    const ketcher = { getSmiles: vi.fn().mockRejectedValue(new Error("iframe unavailable")) };
    const frameWindow = { ketcher, Event, dispatchEvent: vi.fn(), scrollTo: vi.fn() };
    const structure = structureFixture("CCO", ketcher);
    const { result } = renderHook(() => useTgStructureCanvas({
      structure,
      onStructureChanged: vi.fn()
    }));

    await expect(result.current.peekCanvasState()).resolves.toMatchObject({
      smiles: "CCO",
      canvasDirty: true
    });
  });

  it("在文本模式标准化并应用结构，同时保留聚合物端基", async () => {
    const structure = structureFixture("");
    apiMocks.standardizeSmiles.mockResolvedValue({
      input_smiles: "*CC*",
      standardized_smiles: "CC"
    });
    const onStructureChanged = vi.fn();
    const { result } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged }));

    await expect(result.current.applyTextStructure(" *CC* ")).resolves.toEqual({
      applied: true,
      smiles: "*CC*"
    });
    expect(structure.workspace.commitSmiles).toHaveBeenCalledWith("*CC*");
    expect(onStructureChanged).toHaveBeenCalledOnce();
  });

  it("将可编辑 SMILES 防抖校验后写入 Ketcher 画板", async () => {
    let editorSmiles = "*CC*";
    const clear = vi.fn(async () => {
      editorSmiles = "";
    });
    const setMolecule = vi.fn(async (value: string) => {
      editorSmiles = value;
    });
    const ketcher = {
      clear,
      setMolecule,
      getSmiles: vi.fn(async () => editorSmiles),
      getMolfile: vi.fn().mockResolvedValue("old-molfile")
    };
    const structure = structureFixture("*CC*", ketcher);
    const onStructureChanged = vi.fn();
    const { result } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged }));

    act(() => result.current.updateSmilesDraft("*CO*"));
    expect(result.current.smilesDraftState).toBe("pending");
    expect(apiMocks.standardizeSmiles).not.toHaveBeenCalled();

    await vi.waitFor(() => expect(result.current.smilesDraftState).toBe("synced"), {
      timeout: 2000
    });

    expect(apiMocks.standardizeSmiles).toHaveBeenCalledWith({ smiles: "*CO*" });
    expect(clear).toHaveBeenCalledOnce();
    expect(setMolecule).toHaveBeenCalledWith("*CO*");
    expect(structure.workspace.commitSmiles).toHaveBeenCalledWith("*CO*");
    expect(onStructureChanged).toHaveBeenCalledOnce();
    expect(result.current.smilesDraft).toBe("*CO*");
    expect(result.current.smilesDraftState).toBe("synced");
  });

  it("无效 SMILES 保留原画板并显示可恢复错误", async () => {
    const structure = structureFixture("*CC*");
    apiMocks.standardizeSmiles.mockRejectedValue(new Error("invalid smiles"));
    const { result } = renderHook(() => useTgStructureCanvas({
      structure,
      onStructureChanged: vi.fn()
    }));

    act(() => result.current.updateSmilesDraft("*C("));
    let applied = true;
    await act(async () => {
      applied = await result.current.flushSmilesDraft();
    });

    expect(applied).toBe(false);
    expect(structure.workspace.commitSmiles).not.toHaveBeenCalled();
    expect(result.current.smilesDraft).toBe("*C(");
    expect(result.current.smilesDraftState).toBe("error");
    expect(result.current.smilesDraftError).toContain("原画板未修改");
  });

  it("忽略已失效的文本校验结果，只应用最后一次输入", async () => {
    let resolveFirst: ((value: { input_smiles: string; standardized_smiles: string }) => void) | null = null;
    apiMocks.standardizeSmiles
      .mockImplementationOnce(() => new Promise((resolve) => {
        resolveFirst = resolve;
      }))
      .mockResolvedValueOnce({ input_smiles: "*CN*", standardized_smiles: "*CN*" });
    const structure = structureFixture("*CC*");
    const { result } = renderHook(() => useTgStructureCanvas({
      structure,
      onStructureChanged: vi.fn()
    }));

    act(() => result.current.updateSmilesDraft("*CO*"));
    let firstSync: Promise<boolean> | null = null;
    act(() => {
      firstSync = result.current.flushSmilesDraft();
    });
    await vi.waitFor(() => expect(apiMocks.standardizeSmiles).toHaveBeenCalledTimes(1));

    act(() => result.current.updateSmilesDraft("*CN*"));
    let secondSync: Promise<boolean> | null = null;
    act(() => {
      secondSync = result.current.flushSmilesDraft();
    });
    act(() => resolveFirst?.({ input_smiles: "*CO*", standardized_smiles: "*CO*" }));

    await act(async () => {
      expect(await firstSync).toBe(false);
      expect(await secondSync).toBe(true);
    });
    expect(structure.workspace.commitSmiles).toHaveBeenCalledTimes(1);
    expect(structure.workspace.commitSmiles).toHaveBeenCalledWith("*CN*");
    expect(result.current.smilesDraft).toBe("*CN*");
  });

  it("文本模式清空共享结构而不要求编辑器存在", async () => {
    const structure = structureFixture("CC");
    const { result } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));

    await expect(result.current.clearCanvas()).resolves.toBe(true);
    expect(structure.workspace.commitSmiles).toHaveBeenCalledWith("");
  });

  it("延迟注册编辑器后通过共享状态就绪并恢复结构", async () => {
    const workspace = new StructureWorkspace("CC");
    const structure = { smiles: "CC", workspace, setSmiles: workspace.setSmiles, getCurrentSmiles: workspace.getCurrentSmiles };
    let value = "";
    const setMolecule = vi.fn(async (source: string) => { value = source; });
    const editor = createKetcherAdapter({
      getSmiles: async () => value, setMolecule, clear: async () => { value = ""; },
      changeEvent: { add: vi.fn(), remove: vi.fn() }
    });
    editor.settle = async () => {};
    const { result, unmount } = renderHook(() => useTgStructureCanvas({ structure, onStructureChanged: vi.fn() }));
    let lease!: ReturnType<StructureWorkspace["mountEditor"]>;
    await act(async () => { lease = workspace.mountEditor(); await lease.initialize(editor); });
    expect(result.current.isEditorReady).toBe(true);
    expect(setMolecule).toHaveBeenCalledWith("CC");
    unmount();
    lease.dispose();
  });
});
