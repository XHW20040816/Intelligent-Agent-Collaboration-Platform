import { Alert, Button, Card, Empty, Input, Space, Tag, Typography } from 'antd';
import { Hierarchia as PartitionOutlined } from '../../../components/GreekIcons';

import { useKnowledge } from '../context';
import { graphNodeLabel } from '../graphHelpers';

/** 概念关联路径：两个概念之间经知识与证据形成的路径 */
export function GraphRelatedCard() {
  const {
    graphRelated,
    graphConceptA,
    setGraphConceptA,
    graphConceptB,
    setGraphConceptB,
    handleGraphRelated,
    graphBusy,
  } = useKnowledge();

  return (
    <Card size="small" title="概念关联路径：两个概念之间经知识与证据形成的路径">
      <Space wrap style={{ marginBottom: 12 }}>
        <Input
          placeholder="概念 A 的 concept_id"
          value={graphConceptA}
          onChange={(e) => setGraphConceptA(e.target.value)}
          style={{ width: 240 }}
          allowClear
        />
        <Input
          placeholder="概念 B 的 concept_id"
          value={graphConceptB}
          onChange={(e) => setGraphConceptB(e.target.value)}
          style={{ width: 240 }}
          allowClear
          onPressEnter={handleGraphRelated}
        />
        <Button
          type="primary"
          icon={<PartitionOutlined />}
          loading={graphBusy === 'related'}
          onClick={handleGraphRelated}
        >
          查询路径
        </Button>
      </Space>

      {graphRelated &&
        (graphRelated.enabled === false ? (
          <Alert
            type="warning"
            showIcon
            message="图投影未启用或查询失败"
            description={graphRelated.error || '后端未开启 Neo4j（NEO4J_ENABLED=false）'}
          />
        ) : graphRelated.paths.length === 0 ? (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="两个概念之间没有可达路径" />
        ) : (
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            {graphRelated.paths.map((path, index) => (
              <div key={`path-${index}`}>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  路径 {index + 1} · {path.length} 跳
                </Typography.Text>
                <div style={{ marginTop: 4 }}>
                  {path.nodes.map((node, nodeIndex) => (
                    <span key={`${index}-${nodeIndex}`}>
                      {nodeIndex > 0 && (
                        <Typography.Text type="secondary" style={{ margin: '0 4px' }}>
                          →
                        </Typography.Text>
                      )}
                      <Tag color="geekblue">{graphNodeLabel(node)}</Tag>
                    </span>
                  ))}
                </div>
              </div>
            ))}
          </Space>
        ))}
      {!graphRelated && (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description="填写两个概念的 ID 后查询它们在图上的关联路径"
        />
      )}
    </Card>
  );
}
