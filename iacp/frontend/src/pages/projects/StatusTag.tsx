import { Tag } from 'antd';

import { STATUS_META } from './statusMeta';

/** 产物状态标签：未做完整验证时不能显示成"就绪" */
export function StatusTag({ status, degraded }: { status?: string; degraded?: boolean }) {
  const meta = STATUS_META[status || 'ready'] || STATUS_META.ready;
  // 没做完整验证（缺 tsc / 缺依赖 / 语言暂不支持）时不能显示成"就绪"，
  // 否则又是一次假阳性：项目页说"验证通过"，实际一个字都没编译过。
  if (degraded && (status === 'ready' || status === 'partial')) {
    return (
      <Tag
        color="warning"
        title="未完成完整验证：可能缺少 TypeScript/依赖、测试运行器缺失，或该语言暂不支持编译验证"
        style={{ cursor: 'help' }}
      >
        {meta.label}·未全验
      </Tag>
    );
  }
  return (
    <Tag color={meta.color} title={meta.tip} style={{ cursor: 'help' }}>
      {meta.label}
    </Tag>
  );
}
