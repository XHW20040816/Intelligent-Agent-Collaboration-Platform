/* eslint-disable react-refresh/only-export-components */
/* ═══════════════════════════════════════════════════════════════
   IACP 图标库 · 现代极简 × 古希腊美学
   纤细线条（1.3px）、几何规整、currentcolor 继承主题色
   ═══════════════════════════════════════════════════════════════ */
import type { CSSProperties, ReactNode } from 'react';

export interface GIconProps {
  size?: number;
  style?: CSSProperties;
  className?: string;
}

function Svg({ size = 24, style, className, children }: GIconProps & { children: ReactNode }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.3}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      style={style}
      aria-hidden
    >
      {children}
    </svg>
  );
}

/* ─── 橄榄枝（徽标 · 生长与协作） ─── */
export const OliveBranch = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M12 22C10.8 16 9.6 10 7.2 3.6" />
    <path d="M12 22c1.2-6 2.4-12 4.8-18.4" />
    <path d="M10.2 17c-2.6.4-4.8-.7-5.6-3 2.6-.4 4.8.7 5.6 3Z" fill="currentColor" stroke="none" />
    <path d="M13.8 17c2.6.4 4.8-.7 5.6-3-2.6-.4-4.8.7-5.6 3Z" fill="currentColor" stroke="none" />
    <path
      d="M9.6 11.6c-2.4.2-4.3-1-4.8-3.2 2.4-.2 4.3 1 4.8 3.2Z"
      fill="currentColor"
      stroke="none"
      opacity="0.85"
    />
    <path
      d="M14.4 11.6c2.4.2 4.3-1 4.8-3.2-2.4-.2-4.3 1-4.8 3.2Z"
      fill="currentColor"
      stroke="none"
      opacity="0.85"
    />
    <path
      d="M8.6 6.8C6.6 6.8 5 5.4 4.9 3.4c2-.1 3.6 1.2 3.7 3.4Z"
      fill="currentColor"
      stroke="none"
      opacity="0.7"
    />
    <path
      d="M15.4 6.8c2 0 3.6-1.4 3.7-3.4-2-.1-3.6 1.2-3.7 3.4Z"
      fill="currentColor"
      stroke="none"
      opacity="0.7"
    />
  </Svg>
);

/* ─── 月桂环（荣誉 · 成就） ─── */
export const LaurelWreath = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M9.4 20.6C4.7 18.9 2.2 14.4 3.2 9.4" />
    <path d="M14.6 20.6C19.3 18.9 21.8 14.4 20.8 9.4" />
    <path d="M10.9 21l1.1-1.4 1.1 1.4" />
    <path d="M4.6 12.2l-2.3-.4M5.3 9L3 7.6M7.4 6.2L6 4" />
    <path d="M19.4 12.2l2.3-.4M18.7 9L21 7.6M16.6 6.2L18 4" />
  </Svg>
);

/* ─── 回纹（希腊钥匙 · 知识印记） ─── */
export const MeanderKey = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M4 4H20V20H8V10H14V14H11" />
  </Svg>
);

/* ─── 多立克柱（结构 · 支撑） ─── */
export const DoricColumn = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M6 4H18" />
    <path d="M8 6H16" />
    <path d="M9.4 6L10.4 19" />
    <path d="M14.6 6L13.6 19" />
    <path d="M11.2 6v13" />
    <path d="M12.8 6v13" />
    <path d="M7.6 19H16.4" />
    <path d="M5.4 21H18.6" />
  </Svg>
);

/* ─── 断柱（失败 · 错误） ─── */
export const BrokenColumn = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M6.5 4H17.5" />
    <path d="M8.5 6H15.5" />
    <path d="M10.2 6L9.6 9.8l1.2 1.6-.8 2.4" />
    <path d="M13.8 6l.6 4.4-1.2 1.6.7 2.2" />
    <path d="M7 18H17" />
    <path d="M5.4 20H18.6" />
  </Svg>
);

/* ─── 石碑（铭刻 · API 文档） ─── */
export const Stele = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M6 5c0-1.1.9-2 2-2h8c1.1 0 2 .9 2 2v16H6Z" />
    <path d="M9 8h6M9 11.5h6M9 15h3.5" />
  </Svg>
);

/* ─── 日晷仪盘（仪表盘 · 观测） ─── */
export const Dial = (p: GIconProps) => (
  <Svg {...p}>
    <circle cx="12" cy="12" r="8.5" />
    <path d="M12 1.5v2M12 20.5v2M1.5 12h2M20.5 12h2" />
    <path d="M12 12l4.2-3.8" />
    <circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none" />
  </Svg>
);

/* ─── 日晷（历史 · 时间） ─── */
export const Sundial = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M4.5 16h15" />
    <path d="M4.5 16a7.5 7.5 0 0 1 15 0" />
    <path d="M12 16L8.2 6.2" />
    <path d="M12 8.5v1.7M6.7 10.7l1.3 1.2M17.3 10.7L16 11.9" />
    <path d="M5 19h14" />
  </Svg>
);

/* ─── 机关人（智能体） ─── */
export const Automaton = (p: GIconProps) => (
  <Svg {...p}>
    <circle cx="12" cy="9.5" r="4.2" />
    <path d="M12 5.3V3.2" />
    <circle cx="12" cy="2.4" r="0.8" fill="currentColor" stroke="none" />
    <path d="M4.5 20c0-4.8 3.1-6.3 7.5-6.3s7.5 1.5 7.5 6.3" />
  </Svg>
);

/* ─── 洞察之眼（意图解析） ─── */
export const EyeOfInsight = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M2.5 12c3-4.4 6.1-5.9 9.5-5.9s6.5 1.5 9.5 5.9c-3 4.4-6.1 5.9-9.5 5.9S5.5 16.4 2.5 12Z" />
    <circle cx="12" cy="12" r="3.1" />
    <circle cx="12" cy="12" r="1.1" fill="currentColor" stroke="none" />
  </Svg>
);

/* ─── 层级树（任务编排） ─── */
export const Hierarchia = (p: GIconProps) => (
  <Svg {...p}>
    <circle cx="12" cy="4.6" r="2.4" />
    <circle cx="5.2" cy="18" r="2.4" />
    <circle cx="18.8" cy="18" r="2.4" />
    <path d="M10.2 6.1L7.1 15.6" />
    <path d="M13.8 6.1L16.9 15.6" />
    <path d="M7.6 18h8.8" />
  </Svg>
);

/* ─── 剧场令牌（执行 · 播放） ─── */
export const TheaterPlay = (p: GIconProps) => (
  <Svg {...p}>
    <circle cx="12" cy="12" r="9" />
    <path d="M9.6 8.2L15.8 12l-6.2 3.8Z" />
  </Svg>
);

/* ─── 双耳瓶（证据存储 · 知识库） ─── */
export const Amphora = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M8 3.2h8" />
    <path d="M9.6 3.2v3.2M14.4 3.2v3.2" />
    <path d="M9.6 6.4c-2 1.4-3 3.8-2.3 6.5.7 2.7 2.4 4.3 4.7 5.7" />
    <path d="M14.4 6.4c2 1.4 3 3.8 2.3 6.5-.7 2.7-2.4 4.3-4.7 5.7" />
    <path d="M10.2 19.4h3.6" />
    <path d="M9 21.4h6" />
    <path d="M9.6 4.6c-2.2.4-2.8 2-1.8 3.8" />
    <path d="M14.4 4.6c2.2.4 2.8 2 1.8 3.8" />
  </Svg>
);

/* ─── 卷轴信函（消息 · 文档） ─── */
export const PapyrusScroll = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M6 4h13v13c0 2.2-1.8 4-4 4H5c1.8 0 3-1.8 3-4V6c0-1.1-.9-2-2-2Z" />
    <path d="M11 8h5.4M11 11.4h5.4M11 14.8h2.8" />
  </Svg>
);

/* ─── 典籍（知识条目 · LLMWiki） ─── */
export const Codex = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M12 6C9.6 4.4 6.6 4 3.6 4.4v13.8c3-.4 6 0 8.4 1.6" />
    <path d="M12 6c2.4-1.6 5.4-2 8.4-1.6v13.8c-3-.4-6 0-8.4 1.6" />
    <path d="M12 6v13.8" />
  </Svg>
);

/* ─── 星座网络（业务本体 · Ontology） ─── */
export const Constellation = (p: GIconProps) => (
  <Svg {...p}>
    <circle cx="5.2" cy="7.2" r="1.9" />
    <circle cx="18.8" cy="7.2" r="1.9" />
    <circle cx="12" cy="17.2" r="1.9" />
    <path d="M6.9 8.3L10.6 15.1" />
    <path d="M17.1 8.3L13.4 15.1" />
    <path d="M7.1 7.2h9.8" />
    <circle cx="12" cy="10.2" r="1" fill="currentColor" stroke="none" />
  </Svg>
);

/* ─── 迷宫（设置 · 配置） ─── */
export const Labyrinth = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M3 3h18v18H7V7h10v10h-6v-6h4" />
  </Svg>
);

/* ─── 蛇杖（健康 · 医护） ─── */
export const Asclepius = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M12 2.6v18.8" />
    <path d="M12 5c-3.4.2-4.2 3.4-1.6 4 3.2.7 3.8 3.4.8 4.1-3 .7-2.6 3.3.4 3.8 2.3.3 2.6 2.5.6 3.3" />
  </Svg>
);

/* ─── 几何文件夹（项目） ─── */
export const FolderGeometric = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M3 6c0-1.1.9-2 2-2h4l2 2.5h8c1.1 0 2 .9 2 2v9.5c0 1.1-.9 2-2 2H5c-1.1 0-2-.9-2-2Z" />
  </Svg>
);

/* ─── 括号对（代码 · IDE） ─── */
export const CodeBrackets = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M8.4 7.2L3.8 12l4.6 4.8" />
    <path d="M15.6 7.2L20.2 12l-4.6 4.8" />
  </Svg>
);

/* ─── 侧影胸像（用户） ─── */
export const ProfileBust = (p: GIconProps) => (
  <Svg {...p}>
    <circle cx="12" cy="8.4" r="4" />
    <path d="M4.4 20c0-4.4 3.2-6.6 7.6-6.6s7.6 2.2 7.6 6.6" />
  </Svg>
);

/* ─── 放大镜（搜索） ─── */
export const SearchLoupe = (p: GIconProps) => (
  <Svg {...p}>
    <circle cx="10.4" cy="10.4" r="6" />
    <path d="M14.9 14.9l5.7 5.7" />
  </Svg>
);

/* ─── 心（心率 · 健康备用） ─── */
export const HeartGeo = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M12 20.2C5.2 15.4 2.6 11.8 4.6 8.2c1.6-2.6 5-2.6 7.4.4 2.4-3 5.8-3 7.4-.4 2 3.6-.6 7.2-7.4 12Z" />
  </Svg>
);

/* ─── 对勾（完成 · 确认） ─── */
export const CheckLaurel = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M5 12.6l4.8 4.8L19 7.4" />
  </Svg>
);

/* ─── 叉（关闭 · 取消） ─── */
export const CloseX = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M6.4 6.4l11.2 11.2M17.6 6.4L6.4 17.6" />
  </Svg>
);

/* ─── 十字（添加） ─── */
export const PlusGeo = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M12 5.4v13.2M5.4 12h13.2" />
  </Svg>
);

/* ─── 瓮（删除 · 清空） ─── */
export const BinUrn = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M5.4 6.4h13.2" />
    <path d="M8.6 6.4v-2h6.8v2" />
    <path d="M6.8 6.4L7.6 20h8.8l.8-13.6" />
    <path d="M10.4 10v6.4M13.6 10v6.4" />
  </Svg>
);

/* ─── 环旋（刷新 · 重载） ─── */
export const ReloadArc = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M21 12a9 9 0 1 1-9-9c2.5 0 4.9 1 6.7 2.7L21 8" />
    <path d="M21 3v5h-5" />
  </Svg>
);

/* ─── 三足鼎（运行中 · 神谕之器） ─── */
export const Tripod = (p: GIconProps) => (
  <Svg {...p}>
    <path d="M5.6 7.2h12.8" />
    <path d="M5.6 7.2c0 1.8 2.4 2.8 6.4 2.8s6.4-1 6.4-2.8" />
    <path d="M7.2 10.4L5.2 19.6" />
    <path d="M16.8 10.4l2 9.2" />
    <path d="M12 10.4v9.2" />
    <path d="M5.6 6.4C4 5 4.4 3.4 5.6 2.6" />
    <path d="M18.4 6.4c1.6-1.4 1.2-3-.0-3.8" />
  </Svg>
);

/* 聚合导出 */
export const GreekIcons = {
  OliveBranch,
  LaurelWreath,
  MeanderKey,
  DoricColumn,
  BrokenColumn,
  Stele,
  Dial,
  Sundial,
  Automaton,
  EyeOfInsight,
  Hierarchia,
  TheaterPlay,
  Amphora,
  PapyrusScroll,
  Codex,
  Constellation,
  Labyrinth,
  Asclepius,
  FolderGeometric,
  CodeBrackets,
  ProfileBust,
  SearchLoupe,
  HeartGeo,
  CheckLaurel,
  CloseX,
  PlusGeo,
  BinUrn,
  ReloadArc,
  Tripod,
};

export type GreekIconName = keyof typeof GreekIcons;
