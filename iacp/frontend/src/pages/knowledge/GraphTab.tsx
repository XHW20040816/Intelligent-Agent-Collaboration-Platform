import { Alert, Space } from 'antd';

import { GraphImpactCard } from './graph/GraphImpactCard';
import { GraphProjectCard } from './graph/GraphProjectCard';
import { GraphRebuildCard } from './graph/GraphRebuildCard';
import { GraphRelatedCard } from './graph/GraphRelatedCard';
import { GraphTaskCard } from './graph/GraphTaskCard';
import { GraphTraceCard } from './graph/GraphTraceCard';

/** 第四层 Neo4j · 六个只读查询 + 一个管理员维护入口 */
export function GraphTab() {
  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Alert
        type="info"
        showIcon
        message="第四层是派生投影：查询直接读图库，未启用（NEO4J_ENABLED=false）或图服务异常时返回空结果，不影响前三层与任务执行。"
      />
      <GraphTraceCard />
      <GraphRelatedCard />
      <GraphProjectCard />
      <GraphTaskCard />
      <GraphImpactCard />
      <GraphRebuildCard />
    </Space>
  );
}
