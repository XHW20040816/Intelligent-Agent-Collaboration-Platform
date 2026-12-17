import { Button, Card, Empty, List, Space, Spin, Tag, Typography } from 'antd';
import {
  Constellation as ApartmentOutlined,
  PlusGeo as PlusOutlined,
} from '../../components/GreekIcons';

import { useKnowledge } from './context';

/** 第三层 Ontology · 业务概念与术语 */
export function OntologyTab() {
  const { concepts, conceptsLoading, isAdmin, setConceptModalOpen } = useKnowledge();

  return (
    <Card
      extra={
        isAdmin && (
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setConceptModalOpen(true)}>
            添加概念
          </Button>
        )
      }
    >
      {conceptsLoading ? (
        <Spin style={{ display: 'block', margin: '40px auto' }} />
      ) : concepts.length === 0 ? (
        <Empty description="暂无业务概念，点击「添加概念」或先整理知识自动抽取" />
      ) : (
        <List
          data-i18n-ignore
          dataSource={concepts}
          renderItem={(item) => (
            <List.Item>
              <List.Item.Meta
                title={
                  <Space size={4} wrap>
                    <ApartmentOutlined />
                    <Typography.Text strong>{item.name}</Typography.Text>
                    {item.domain && <Tag color="green">{item.domain}</Tag>}
                    {item.parent_id && (
                      <Tag color="default">父概念: {item.parent_id.slice(0, 8)}...</Tag>
                    )}
                  </Space>
                }
                description={
                  <Space direction="vertical" size={2}>
                    {item.definition && (
                      <Typography.Text type="secondary">{item.definition}</Typography.Text>
                    )}
                    {item.synonyms?.length > 0 && (
                      <Space size={4} wrap>
                        {item.synonyms.map((s) => (
                          <Tag key={s}>{s}</Tag>
                        ))}
                      </Space>
                    )}
                  </Space>
                }
              />
            </List.Item>
          )}
        />
      )}
    </Card>
  );
}
