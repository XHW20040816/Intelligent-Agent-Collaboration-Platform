/**
 * 全站界面文案翻译层。
 *
 * 项目页面数量多、文案分散在各页 JSX 中，逐条改写 JSX 既容易漏、也会让
 * 业务代码充斥 i18n 调用。这里在渲染结果上做一层"界面文案翻译"：
 * - 只翻译包含汉字的文本节点与 placeholder/title/aria-label/alt 属性；
 * - 词条缺失时保留原文（绝不出现空白或 key）；
 * - 接口文档正文、用户业务数据等"内容数据"用 data-i18n-ignore 显式排除；
 *   示例页（Examples）的示例提示词已纳入翻译，词条见 locales/uiText.ts；
 * - 切换回中文时按记录恢复原文，不依赖重新加载。
 *
 * 该层与 useI18n 的 t() 并存：导航、登录等关键文案仍走显式词条，保证
 * 组件测试可以断言；页面级文案由本层统一兜底。
 */
import { EN_TEXT } from './locales/uiText';

const CJK = /[\u4e00-\u9fff]/;
const ATTRS = ['placeholder', 'title', 'aria-label', 'alt'] as const;
// code 不在跳过列表：示例页的行内 code 片段（如页面名引用）也含界面文案。
// textarea 也不跳过：它的正文由 value 属性控制、不会被文本翻译改动，
// 但 placeholder 属于界面文案，跳过会导致弹窗里仍有中文占位符。
const SKIP_SELECTOR = '[data-i18n-ignore], .monaco-editor, pre, script, style';

/** 带数字的动态文案：整句无法做静态词条，用少量模式覆盖计数与汇总句。 */
const PATTERNS: Array<[RegExp, string]> = [
  [/^共 (\d+) 条意图$/, 'Total $1 intents'],
  [/^共 (\d+) 个项目$/, '$1 projects in total'],
  [/^共 (\d+) 条消息$/, 'Total $1 messages'],
  [/^共 (\d+) 条$/, '$1 entries'],
  [
    /^共 (\d+) 个接口 · 列表由后端 OpenAPI 实时生成$/,
    '$1 endpoints · generated live from backend OpenAPI',
  ],
  [
    /^共 (\d+) 个接口 · OpenAPI 加载失败，当前显示静态路由清单$/,
    '$1 endpoints · OpenAPI failed to load, showing the static route list',
  ],
  // Agents 页“最近心跳”标签（HeartbeatTag 的动态文案）
  // 运行指标的时间差可能带小数（如 12.4s）
  [/^([\d.]+)s 前$/, '$1s ago'],
  [/^已失联 (\d+)s$/, 'Lost for $1s'],
  // Examples 页子任务依赖提示（Tooltip title 为动态拼接，无法做静态词条）
  [/^依赖: (.+)$/, 'Depends on: $1'],
  // IDE 项目选择器的选项标签：项目名是业务数据，只翻译计数后缀
  [/^(.{1,60})[ ]{2}\((\d+) 文件\)$/, '$1  ($2 files)'],
  // ── 页面内动态提示（toast / 状态条 / 分片进度等） ──────────────
  [/^(\d+)\/(\d+) 片$/, '$1/$2 chunks'],
  [/^启用 (.+)$/, 'Enable $1'],
  [/^确定删除 (.+) 吗？$/, 'Delete $1?'],
  [/^任务已创建: (.+)$/, 'Task created: $1'],
  [/^任务已创建并启动执行：(.+)$/, 'Task created and started: $1'],
  [/^任务执行结束，最终状态: (.+)$/, 'Task finished, final status: $1'],
  [/^提交意图失败：(.+)$/, 'Failed to submit intent: $1'],
  [/^项目 "(.+)" \((\d+) 个文件\) 上传成功$/, 'Project "$1" ($2 files) uploaded'],
  [/^已导入技能: (.+)$/, 'Skill imported: $1'],
  [/^已清空 (\d+) 条证据$/, 'Cleared $1 evidence items'],
  [/^已审批 (\d+) 个待上线智能体$/, 'Approved $1 pending Agents'],
  [
    /^已提交修复：重跑 (\d+) 个节点，进度见任务页$/,
    'Fix submitted: rerunning $1 nodes, see the task page for progress',
  ],
  [
    /^已续跑：重跑 (\d+) 个节点，保留 (\d+) 个已完成节点$/,
    'Resumed: rerunning $1 nodes, kept $2 completed nodes',
  ],
  [/^整理完成，生成 (\d+) 条知识条目$/, 'Organized: generated $1 knowledge entries'],
  [/^智能体 (.+) 注册成功$/, 'Agent $1 registered'],
  [/^智能体 (.+) 已更新$/, 'Agent $1 updated'],
  [/^已启用 (.+)$/, 'Enabled $1'],
  [/^已禁用 (.+)$/, 'Disabled $1'],
  [/^已删除 (.+)$/, 'Deleted $1'],
  [/^WebSocket 已断开，(\d+)s 后重连$/, 'WebSocket disconnected, reconnecting in $1s'],
  [/^保存于 (.+)，可恢复上次输入的内容。$/, 'Saved at $1; your previous input can be restored.'],
  // ── 运维中心：回收站与冲突裁决 ────────────────────────
  [/^已移入回收站：(.+)$/, 'Moved to recycle bin: $1'],
  [/^已恢复：(.+)$/, 'Restored: $1'],
  [/^恢复 (.+)？$/, 'Restore $1?'],
  [/^已物理删除 (\d+) 个过期对象$/, 'Permanently deleted $1 expired objects'],
  [/^生命周期规则已配置：(.+)$/, 'Lifecycle rule configured: $1'],
  [/^冲突已裁决：(.+)$/, 'Conflict resolved: $1'],
  [/^冲突 (.+) 裁决方式$/, 'Resolution for conflict $1'],
  // ── 用户 / 角色 / 团队 ────────────────────────────────
  [/^所属团队 (.+)$/, 'Team of $1'],
  [/^角色 (.+) 已更新$/, 'Role $1 updated'],
  [/^角色 (.+) 已删除$/, 'Role $1 deleted'],
  [/^删除角色 (.+)？$/, 'Delete role $1?'],
  [/^编辑角色 · (.+)$/, 'Edit role · $1'],
  [/^删除团队 (.+)？$/, 'Delete team $1?'],
  [
    /^团队已删除：(\d+) 名成员移出，(\d+) 条知识收回私有$/,
    'Team deleted: $1 members removed, $2 knowledge entries reverted to private',
  ],
  [/^(.+)（(\d+) 人）$/, '$1 ($2 members)'],
  // ── 健康检查 / 审计 ───────────────────────────────────
  [/^清理 (\d+) 天前的审计日志？$/, 'Purge audit logs older than $1 days?'],
  [/^已清理 (\d+) 条 (\d+) 天前的审计日志$/, 'Purged $1 audit entries older than $2 days'],
  [
    /^（另有 (\d+) 条历史盖章行不在主链）$/,
    '($1 historical sealed rows are outside the main chain)',
  ],
  // ── 知识库：图投影与质量检测 ──────────────────────────
  [
    /^图投影已重建：(\d+) 个概念 \/ (\d+) 个任务 \/ (\d+) 个文件$/,
    'Graph projection rebuilt: $1 concepts / $2 tasks / $3 files',
  ],
  [
    /^重建完成：概念 (\d+) · 文章 (\d+) · 证据 (\d+) · 任务 (\d+) · 子任务 (\d+) · Agent (\d+) · 文件 (\d+)$/,
    'Rebuild complete: $1 concepts · $2 articles · $3 evidence · $4 tasks · $5 subtasks · $6 agents · $7 files',
  ],
  [/^\/ 上限 (\d+)$/, '/ limit $1'],
  [
    /^为控制单次开销，本次只统计了最近 (\d+) 条（共 (\d+) 条可见）。调大扫描上限可覆盖更多条目。$/,
    'To cap the cost, only the latest $1 entries were scanned ($2 visible in total). Raise the scan limit to cover more.',
  ],
  // ── 项目：授权 / 上传 / 转交 ──────────────────────────
  [/^撤销 (.+) 的 (.+) 授权？$/, 'Revoke $2 from $1?'],
  [/^已生成 (\d+) 个恢复码$/, 'Generated $1 recovery codes'],
  [/^(.+) 起生效$/, 'Effective from $1'],
  [/^(.+) 到期$/, 'Expires $1'],
  [/^项目 "(.+)" 分片上传成功并已创建项目$/, 'Project "$1" uploaded in chunks and created'],
  [
    /^续传完成：项目 "(.+)" 分片上传成功并已创建项目$/,
    'Resume complete: project "$1" uploaded in chunks and created',
  ],
  // ── 智能体 / 技能 ─────────────────────────────────────
  [/^已添加智能体 (.+)$/, 'Agent $1 added'],
  [/^已注册全局智能体 (.+)$/, 'Global agent $1 registered'],
  [/^请检查表单必填项：(.+)$/, 'Please check the required fields: $1'],
  [/^已审批 (.+)$/, 'Approved $1'],
  [/^已启动 (.+) 的托管服务$/, 'Started the managed service for $1'],
  [/^已停止 (.+) 的托管服务$/, 'Stopped the managed service for $1'],
  [/^(.+) 的托管服务当前未运行$/, 'The managed service for $1 is not running'],
  [/^已在库内 (\d+) 个文件$/, '$1 files already in the library'],
  // ── 群聊协商 ──────────────────────────────────────────
  [/^第 (\d+) 层 · 待认领节点$/, 'Level $1 · nodes to claim'],
  [/^第 (\d+) 层$/, 'Level $1'],
  [/^第 (\d+) 轮$/, 'Round $1'],
  [/^(\d+) 位成员 · 第 (\d+) 轮$/, '$1 members · round $2'],
  [/^(.+) 接手$/, '$1 took over'],
  [/^· (\d+) 层回退$/, '· $1 fallback levels'],
  // ── 执行监控日志 ──────────────────────────────────────
  [/^任务 (.+)\.\.\. 开始执行$/, 'Task $1… started'],
  [/^任务 (.+)\.\.\. 发送取消信号$/, 'Task $1… cancel signal sent'],
  [/^\[(.+)\] 等待依赖就绪\.\.\.$/, '[$1] waiting for dependencies…'],
  [/^\[(.+)\] 运行中\.\.\.$/, '[$1] running…'],
  [/^\[(.+)\] 自愈重试中\.\.\.$/, '[$1] self-healing retry…'],
  [/^\[(.+)\] 校验输出\.\.\.$/, '[$1] validating output…'],
  [/^\[(.+)\] 完成$/, '[$1] done'],
  [/^\[(.+)\] 已取消$/, '[$1] cancelled'],
  [/^\[(.+)\] 失败: (.*)$/, '[$1] failed: $2'],
  [/^\[WS\] 子任务状态: (.+)$/, '[WS] subtask status: $1'],
  [/^\[WS\] 任务状态: (.+)$/, '[WS] task status: $1'],
  // ── 意图提交 ──────────────────────────────────────────
  [/^意图解析失败：(.+)$/, 'Intent parsing failed: $1'],
  [/^创建任务失败：(.+)$/, 'Failed to create task: $1'],
  [/^启动执行失败：(.+)$/, 'Failed to start execution: $1'],
];

function lookup(text: string): string | undefined {
  const direct = EN_TEXT[text];
  if (direct) return direct;
  // antd 会在两个汉字之间插入空格（如「注 册」「详 情」），
  // 归一化空白后再查一次，避免因此漏译。
  const compact = text.replace(/\s+/g, '');
  const compactHit = EN_TEXT[compact];
  if (compactHit) return compactHit;
  for (const [pattern, replacement] of PATTERNS) {
    const match = text.match(pattern);
    if (match) {
      // 所有 PATTERNS 的 $n 都引用了正则里存在的分组，兜底空串不可达
      /* v8 ignore next */
      return replacement.replace(/\$(\d)/g, (_, index) => match[Number(index)] ?? '');
    }
  }
  return undefined;
}

let lang: 'zh' | 'en' = 'zh';
let observer: MutationObserver | null = null;
let flushScheduled = false;
// 本轮待扫描的变更根元素集合：flush 时只重扫这些根，避免全量扫描 document.body
const pendingRoots = new Set<Node>();
const touchedText: Text[] = [];
const originals = new WeakMap<Text, string>();
const touchedAttrs: Element[] = [];
const attrOriginals = new WeakMap<Element, Map<string, string>>();

function ignored(node: Node | null): boolean {
  const el = node instanceof Element ? node : node?.parentElement;
  return !!el?.closest?.(SKIP_SELECTOR);
}

function translateTextNode(node: Text) {
  if (ignored(node)) return;
  // Text.nodeValue 恒为字符串，null 兜底仅在 DOM 规范外实现中出现
  /* v8 ignore next */
  const raw = node.nodeValue || '';
  const key = raw.trim();
  if (!key || !CJK.test(key)) return;
  const en = lookup(key);
  if (!en) return;
  if (!originals.has(node)) {
    originals.set(node, raw);
    touchedText.push(node);
  }
  // 记录过原文的节点一定能取回原始值，?? raw 只是防御性兜底
  /* v8 ignore next */
  const base = originals.get(node) ?? raw;
  node.nodeValue = base.replace(key, en);
}

function translateAttributes(el: Element) {
  // walk 在进入子元素前已用 ignored 过滤，这里的重复判断不可达
  /* v8 ignore next */
  if (ignored(el)) return;
  for (const attr of ATTRS) {
    const value = el.getAttribute(attr);
    if (!value || !CJK.test(value)) continue;
    const key = value.trim();
    const en = lookup(key);
    if (!en) continue;
    let store = attrOriginals.get(el);
    if (!store) {
      store = new Map();
      attrOriginals.set(el, store);
      touchedAttrs.push(el);
    }
    if (!store.has(attr)) store.set(attr, value);
    el.setAttribute(attr, value.replace(key, en));
  }
}

function walk(root: Node) {
  if (root.nodeType === Node.TEXT_NODE) {
    translateTextNode(root as Text);
    return;
  }
  if (root.nodeType !== Node.ELEMENT_NODE && root.nodeType !== Node.DOCUMENT_FRAGMENT_NODE) return;
  const element = root as Element;
  if (element.nodeType === Node.ELEMENT_NODE && ignored(element)) return;

  if (element.nodeType === Node.ELEMENT_NODE) translateAttributes(element);

  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
  let current = walker.nextNode();
  while (current) {
    if (current.nodeType === Node.TEXT_NODE) translateTextNode(current as Text);
    else if (!ignored(current)) translateAttributes(current as Element);
    current = walker.nextNode();
  }
}

function scheduleTranslate(records: MutationRecord[]) {
  // observer 只在英文模式注册，切回中文时会 disconnect 并清空队列
  /* v8 ignore next */
  if (lang !== 'en') return;
  // childList 的 target 即增删发生的父节点，characterData/attributes 的 target 即文本/元素本身，
  // 收进 Set 去重后本轮只扫这些根
  for (const record of records) {
    if (record.target) pendingRoots.add(record.target);
  }
  // 同一批次只会注册一次 observer 回调，flushScheduled 重入保护不可达
  /* v8 ignore next */
  if (flushScheduled) return;
  flushScheduled = true;
  // 微任务合并同一批次内的多次变更并同步完成翻译：
  // 翻译在任何后续 JS 读取（如 e2e 断言）之前完成，不依赖渲染帧是否被调度——
  // headless CI 里 rAF 可能不被触发，曾导致英文模式下残留中文文案
  queueMicrotask(() => {
    flushScheduled = false;
    if (lang !== 'en') return;
    const roots = Array.from(pendingRoots);
    pendingRoots.clear();
    // 变更记录必然带 target，roots 为空只可能来自空批次，实际不会发生
    /* v8 ignore next */
    if (roots.length === 0) walk(document.body);
    else for (const root of roots) walk(root);
    pruneDetached();
  });
}

function restore() {
  for (const node of touchedText) {
    const original = originals.get(node);
    if (original !== undefined) node.nodeValue = original;
  }
  for (const el of touchedAttrs) {
    const store = attrOriginals.get(el);
    store?.forEach((value, attr) => el.setAttribute(attr, value));
  }
  touchedText.length = 0;
  touchedAttrs.length = 0;
}

// 英文模式下这两个数组强引用被翻译过的节点；切换路由后旧节点已脱离文档，
// 却仍被数组持有，长时间使用会持续涨内存。超过阈值时剔除游离节点，
// 仍连在文档上的节点保留（切回中文时仍能恢复原文）。
function pruneDetached() {
  if (touchedText.length > 5000) {
    const alive = touchedText.filter((node) => node.isConnected);
    touchedText.length = 0;
    for (const node of alive) touchedText.push(node);
  }
  if (touchedAttrs.length > 5000) {
    const alive = touchedAttrs.filter((el) => el.isConnected);
    touchedAttrs.length = 0;
    for (const el of alive) touchedAttrs.push(el);
  }
}

export function setDomLanguage(next: 'zh' | 'en') {
  lang = next;
  if (next === 'en') {
    walk(document.body);
    if (!observer) {
      observer = new MutationObserver((records) => scheduleTranslate(records));
      observer.observe(document.body, {
        childList: true,
        subtree: true,
        characterData: true,
        attributes: true,
        attributeFilter: [...ATTRS],
      });
    }
  } else {
    observer?.disconnect();
    observer = null;
    pendingRoots.clear();
    flushScheduled = false;
    restore();
  }
}
