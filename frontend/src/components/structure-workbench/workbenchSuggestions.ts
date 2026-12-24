import { wildcardCount } from "../../structure/editor";
import type { StructureWorkspaceState } from "../../structure/workspace";
import type { StructureCanvasController } from "./StructureCanvasSurface";

export type WorkbenchSuggestionState =
  | "loading" | "unavailable" | "invalid" | "unsynced" | "busy" | "empty" | "3d" | "molecule" | "connections";

export function getWorkbenchCanvasState(
  canvas: Pick<StructureCanvasController, "isEditorReady" | "isFlipped" | "isBusy" | "smilesDraftState">,
  doc: StructureWorkspaceState,
): WorkbenchSuggestionState {
  if (doc.status === "error") return "unavailable";
  if (!canvas.isEditorReady) return "loading";
  if (canvas.smilesDraftState === "syncing") return "unsynced";
  if (canvas.isBusy) return "busy";
  if (doc.draftError || canvas.smilesDraftState === "error") return "invalid";
  if (doc.dirty || doc.draft !== doc.smiles || canvas.smilesDraftState !== "synced") return "unsynced";
  if (!doc.smiles.trim()) return "empty";
  if (canvas.isFlipped) return "3d";
  // Ketcher may append CXSMILES labels. Only the atom/bond portion denotes connection points.
  return wildcardCount(doc.smiles.split(/\s/, 1)[0]) ? "connections" : "molecule";
}

type Questions = [string, string, string];

type StageQuestions = {
  withoutAttachments: Questions;
  canvasOnly: Questions;
  referenceOnly: Questions;
  canvasAndReference: Questions;
};

const questionsByState: Record<WorkbenchSuggestionState, StageQuestions> = {
  loading: {
    withoutAttachments: [
      "画板加载时，我可以先准备哪种格式的结构文本？",
      "想在编辑器就绪后导入苯环，该怎样写 SMILES？",
      "怎么判断画板已经加载完成，可以开始绘图？",
    ],
    canvasOnly: [
      "编辑器还在加载，我可以把 SMILES 贴到哪里让你先看？",
      "等画板就绪后，我怎样确认输入的 SMILES 已经载入？",
      "如果画板一直停在加载中，我该记录哪些现象？",
    ],
    referenceOnly: [
      "等画板加载时，能先帮我辨认参考图里的结构骨架吗？",
      "请指出参考图里需要放大才能看清的标记。",
      "等编辑器就绪后，我可以从参考图的哪一部分开始画？",
    ],
    canvasAndReference: [
      "画板还在加载，参考图能否先读成一条完整的 SMILES？",
      "从参考图录入结构之前，哪些原子或键需要我先确认？",
      "等画板加载完成，怎样用参考图核对第一次导入的结果？",
    ],
  },
  unavailable: {
    withoutAttachments: [
      "画板不可用时，怎样先保留 SMILES 输入框里的内容？",
      "工作台上的“重试加载画板”该在什么时候用？",
      "重新载入后，我该怎样检查结构是否恢复？",
    ],
    canvasOnly: [
      "画板现在无法使用，我该把哪些报错信息发给你排查？",
      "如果我还有结构文本，怎样在对话里继续分析？",
      "重新载入画板后，可以用什么小分子确认导入功能恢复了？",
    ],
    referenceOnly: [
      "画板暂时打不开，单看参考图能辨认哪些结构片段？",
      "要从参考图保留一份文本记录，哪些细节还需补充？",
      "画板恢复后，怎样从参考图重新录入结构？",
    ],
    canvasAndReference: [
      "画板不可用时，能先把参考图中清晰的部分写成 SMILES 吗？",
      "参考图里哪些标记需要单独记下，方便恢复画板后重画？",
      "重试加载画板后，我应该怎样把恢复的结构和参考图逐项核对？",
    ],
  },
  invalid: {
    withoutAttachments: [
      "SMILES 报错时，怎样区分文本语法错误和编辑器同步失败？",
      "怎样检查 SMILES 里未配对的括号和环编号？",
      "想请你定位报错，我该贴出哪些输入和提示？",
    ],
    canvasOnly: [
      "这次草稿同步报错了，怎样判断下一步该改文本还是重试画板？",
      "如果报错提示 SMILES 无效，我该怎样逐段缩小语法问题的范围？",
      "修正或重试后，我怎么确认新的 SMILES 已经出现在画板上？",
    ],
    referenceOnly: [
      "SMILES 报错了，能先把参考图上看得清楚的片段写出来吗？",
      "参考图里有没有应该在 SMILES 中成对标记的环？",
      "要用参考图排查录入错误，我还需要贴出哪些文本？",
    ],
    canvasAndReference: [
      "草稿报错后，如果我要对照参考图定位问题，还需要贴哪条 SMILES？",
      "参考图中哪些分支或闭环最值得我先检查写法？",
      "修正报错并重新同步后，我该用参考图核对哪些键和标记？",
    ],
  },
  unsynced: {
    withoutAttachments: [
      "如何判断 SMILES 和画板之间还有改动等待同步？",
      "输入 SMILES 和直接在画板上绘图，各自怎样完成同步？",
      "同一个分子同步前后的 SMILES 写法不同，该怎样比较？",
    ],
    canvasOnly: [
      "当前改动还没同步，我可以先贴什么让你帮我检查？",
      "如果我刚在画板上改了键，什么时候可以用“生成SMILES”读回结果？",
      "同步完成后，怎样确认发送给助手的是最新结构？",
    ],
    referenceOnly: [
      "画板还没同步，能先按参考图列出需要核对的原子和键吗？",
      "若要自己对照手里的草稿，参考图上有哪些位置容易看错？",
      "等结构同步后，该怎样用参考图检查这次修改？",
    ],
    canvasAndReference: [
      "同步完成前，能先从参考图读出一段 SMILES 供我手工比对吗？",
      "如果参考图里有立体标记，能指出我稍后该核对哪些位置吗？",
      "要比较参考图和刚改过的画板，我该在什么时候重新附带结构？",
    ],
  },
  busy: {
    withoutAttachments: [
      "画板正在处理操作，怎样判断这次更新已经完成？",
      "趁画板忙碌，我可以先用文本准备哪些结构信息？",
      "如果画板长时间没有响应，排查时要记录什么？",
    ],
    canvasOnly: [
      "画板正在更新，什么时候适合发送最新结构？",
      "正在处理操作时，我该等哪些控件恢复后再编辑？",
      "操作结束后，怎样确认画板和 SMILES 都是最新结果？",
    ],
    referenceOnly: [
      "画板正忙，能先从参考图整理出可辨认的结构片段吗？",
      "参考图里哪些键的方向或标注值得放大确认？",
      "等画板操作完成，该从参考图的哪些特征开始核对结果？",
    ],
    canvasAndReference: [
      "画板正在更新，能先按参考图说明哪些原子相连吗？",
      "等操作结束后，我该先拿参考图核对连接关系还是立体标记？",
      "如果要你比较更新结果和参考图，何时应再附一次画板？",
    ],
  },
  empty: {
    withoutAttachments: [
      "怎样用 SMILES 在空画板上载入乙醇？",
      "如何从零画一个带连接点的聚合物重复单元？",
      "第一次手绘分子时，该从骨架还是取代基开始？",
    ],
    canvasOnly: [
      "请为我生成一个可放到空画板上的乙醇候选结构。",
      "请生成带两个连接点的聚乙烯重复单元，供我确认后放到空画板。",
      "请以异丁烷为例，为空画板准备一个带支链的候选结构。",
    ],
    referenceOnly: [
      "空画板上还没开始画，参考图中哪一段最适合作为起点？",
      "如果我照图手绘，应怎样安排骨架和分支的绘制顺序？",
      "参考图是否足够清晰，可以完整转写成 SMILES？",
    ],
    canvasAndReference: [
      "如果参考图能确定一个完整分子，请为我的空画板生成候选结构。",
      "想从空画板开始照图绘制，哪些细节还需要我补充？",
      "请帮我把参考图中能确定的部分分成几个手绘步骤。",
    ],
  },
  molecule: {
    withoutAttachments: [
      "如何从分子结构识别主要官能团？",
      "怎样根据 SMILES 判断分子是否带电？",
      "查已有物性和预测新性质分别适合用哪个模块？",
    ],
    canvasOnly: [
      "这个分子有哪些可识别的官能团？",
      "当前结构的分子式和形式电荷分别是什么？",
      "这个结构含有几个环，能从哪些键看出来？",
    ],
    referenceOnly: [
      "单看参考图，能辨认出哪些官能团？",
      "参考图中是否标出了电荷或立体化学信息？",
      "我想自己比对两个分子，应按什么顺序核对参考图？",
    ],
    canvasAndReference: [
      "参考图和画板结构能否对应到同一个分子骨架？",
      "对照参考图和画板 SMILES，哪些键或取代位置一致，哪些需要再核实？",
      "参考图里能辨认的电荷或立体标记和画板上相符吗？",
    ],
  },
  connections: {
    withoutAttachments: [
      "结构 SMILES 里的星号通常怎样表示连接点？",
      "如何区分一个待连接的片段和完整的聚合物重复单元？",
      "标记连接点时，怎样记录它相邻的原子和键型？",
    ],
    canvasOnly: [
      "画板结构里共有几个星号连接点？",
      "每个连接点旁边是什么原子，通过什么键相连？",
      "要确定这个片段如何接入更长的链，还缺哪些连接信息？",
    ],
    referenceOnly: [
      "参考图里是否明确画出了连接点或重复单元的边界？",
      "参考图上的星号、括号和端基如果出现，分别该怎样读？",
      "我自己对照结构时，该怎样记录参考图里没有标明的连接位置？",
    ],
    canvasAndReference: [
      "参考图中能辨认的连接位置和画板上的星号能对应起来吗？",
      "对照参考图，画板连接点附近的原子和键型是否一致？",
      "仅凭参考图和当前片段，哪些链的连接关系仍无法确定？",
    ],
  },
  "3d": {
    withoutAttachments: [
      "如何判断一个分子有哪些可旋转键？",
      "二维结构与三维构象分别能说明什么？",
      "为什么同一个 SMILES 可以对应多个构象？",
    ],
    canvasOnly: [
      "根据附带的 SMILES，哪些单键可能旋转？",
      "从这个结构的环和多重键能推断出哪些构象限制？",
      "这条 SMILES 明确记录了哪些立体信息？",
    ],
    referenceOnly: [
      "参考图里有没有能用来判断立体化学的标记？",
      "根据这张参考图，哪些空间关系还不能确定？",
      "我想自己比对三维构象，应先在参考图上认出哪些原子？",
    ],
    canvasAndReference: [
      "参考图上可辨认的立体标记，与当前 SMILES 记录的一致吗？",
      "结合参考图和 SMILES，哪些键可能让这个分子呈现不同构象？",
      "只凭参考图和这条 SMILES，还缺什么信息才能确认实际构象？",
    ],
  },
};

export function getWorkbenchSuggestions(state: WorkbenchSuggestionState, attachCanvas: boolean, hasReferenceImage: boolean): Questions {
  const questions = questionsByState[state];
  if (hasReferenceImage) return attachCanvas ? questions.canvasAndReference : questions.referenceOnly;
  return attachCanvas ? questions.canvasOnly : questions.withoutAttachments;
}
