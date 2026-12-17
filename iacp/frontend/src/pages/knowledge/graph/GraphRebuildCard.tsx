import { Alert, Button, Card, Popconfirm, Typography } from 'antd';
import { ReloadArc as ReloadOutlined } from '../../../components/GreekIcons';

import { useKnowledge } from '../context';

/** 图投影维护（管理员）：从 PostgreSQL 全量重建 */
export function GraphRebuildCard() {
  const { graphRebuild, handleGraphRebuild, graphBusy, isAdmin } = useKnowledge();

  if (!isAdmin) return null;

  return (
    <Card
      size="small"
      title="图投影维护（管理员）"
      extra={
        <Popconfirm
          title="从 PostgreSQL 全量重建图投影？"
          description="幂等 MERGE，不会删除前三层数据；任务较多时耗时较长。"
          onConfirm={handleGraphRebuild}
          okText="开始重建"
          cancelText="取消"
        >
          <Button
            icon={<ReloadOutlined />}
            loading={graphBusy === 'rebuild'}
            aria-label="重建图投影"
          >
            重建图投影
          </Button>
        </Popconfirm>
      }
    >
      <Typography.Text type="secondary">
        图投影丢失或与业务库不一致时，可在此从概念、文章、证据、任务、子任务、Agent
        与文件重建，不依赖 Kafka 事件保留期。
      </Typography.Text>
      {graphRebuild && (
        <Alert
          style={{ marginTop: 12 }}
          type={graphRebuild.enabled ? 'success' : 'warning'}
          showIcon
          message={
            graphRebuild.enabled
              ? `重建完成：概念 ${graphRebuild.concepts ?? 0} · 文章 ${graphRebuild.articles ?? 0} · 证据 ${graphRebuild.evidence ?? 0} · 任务 ${graphRebuild.tasks ?? 0} · 子任务 ${graphRebuild.subtasks ?? 0} · Agent ${graphRebuild.agents ?? 0} · 文件 ${graphRebuild.files ?? 0}`
              : graphRebuild.reason || graphRebuild.error || '图投影未启用，未执行重建'
          }
        />
      )}
    </Card>
  );
}
