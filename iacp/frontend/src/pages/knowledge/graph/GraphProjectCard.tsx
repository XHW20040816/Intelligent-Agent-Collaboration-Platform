import { Alert, Button, Card, Empty, Input, Space, Table, Tag, Typography } from 'antd';
import { Constellation as ApartmentOutlined } from '../../../components/GreekIcons';

import { useKnowledge } from '../context';

/** 项目概念视图：项目产物用到的概念与知识来源 */
export function GraphProjectCard() {
  const { graphProject, graphProjectId, setGraphProjectId, handleGraphProject, graphBusy } =
    useKnowledge();

  return (
    <Card size="small" title="项目概念视图：项目产物用到的概念与知识来源">
      <Space.Compact style={{ width: '100%', marginBottom: 12 }}>
        <Input
          placeholder="项目 ID"
          value={graphProjectId}
          onChange={(e) => setGraphProjectId(e.target.value)}
          onPressEnter={handleGraphProject}
          allowClear
        />
        <Button
          type="primary"
          icon={<ApartmentOutlined />}
          loading={graphBusy === 'project'}
          onClick={handleGraphProject}
        >
          查询项目概念
        </Button>
      </Space.Compact>

      {graphProject &&
        (graphProject.enabled === false ? (
          <Alert
            type="warning"
            showIcon
            message="图投影未启用或查询失败"
            description={graphProject.error || '后端未开启 Neo4j（NEO4J_ENABLED=false）'}
          />
        ) : (
          <Table
            size="small"
            rowKey="concept_id"
            pagination={false}
            dataSource={graphProject.concepts}
            locale={{ emptyText: '该项目的产物未在图投影中关联到概念' }}
            columns={[
              {
                title: '概念',
                dataIndex: 'name',
                key: 'name',
                render: (v: string, row) => v || row.concept_id,
              },
              {
                title: 'concept_id',
                dataIndex: 'concept_id',
                key: 'concept_id',
                render: (v: string) => <Typography.Text code>{v}</Typography.Text>,
              },
              {
                title: '知识来源',
                dataIndex: 'articles',
                key: 'articles',
                render: (v: string[]) =>
                  v?.length ? (
                    <Space size={4} wrap>
                      {v.slice(0, 3).map((id) => (
                        <Tag key={id}>{id}</Tag>
                      ))}
                      {v.length > 3 && <Tag>+{v.length - 3}</Tag>}
                    </Space>
                  ) : (
                    <Typography.Text type="secondary">无</Typography.Text>
                  ),
              },
            ]}
          />
        ))}
      {!graphProject && (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description="输入项目 ID 查看项目产物涉及的概念及其知识来源"
        />
      )}
    </Card>
  );
}
