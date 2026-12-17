import { Button, Card, Empty, List, Popconfirm, Space, Spin, Tag, Typography } from 'antd';
import dayjs from 'dayjs';
import {
  BinUrn as DeleteOutlined,
  Codex as BookOutlined,
  MeanderKey as ShareOutlined,
} from '../../components/GreekIcons';

import { useKnowledge } from './context';
import { visibilityMeta } from './meta';

/** 第二层 LLMWiki · 整理后的知识条目（含可见性流转与详情） */
export function LlmWikiTab() {
  const {
    articles,
    articlesLoading,
    articlesLoadingMore,
    articlesTotal,
    organizing,
    isAdmin,
    handleOrganize,
    openArticleDetail,
    openShare,
    handleArticleDelete,
    loadMoreArticles,
  } = useKnowledge();

  return (
    <Card
      extra={
        isAdmin && (
          <Button
            type="primary"
            icon={<BookOutlined />}
            loading={organizing}
            onClick={handleOrganize}
          >
            整理知识
          </Button>
        )
      }
    >
      {articlesLoading ? (
        <Spin style={{ display: 'block', margin: '40px auto' }} />
      ) : articles.length === 0 ? (
        <Empty description="暂无整理后的知识条目，点击「整理知识」从证据中提炼" />
      ) : (
        <List
          data-i18n-ignore
          dataSource={articles}
          renderItem={(item) => (
            <List.Item
              actions={[
                <Button
                  key="view"
                  type="link"
                  size="small"
                  onClick={() => void openArticleDetail(item)}
                >
                  查看
                </Button>,
                // 可见性只有条目所有者与管理员能改（can_manage 由服务端下发）
                ...(item.can_manage
                  ? [
                      <Button
                        key="share"
                        type="link"
                        size="small"
                        icon={<ShareOutlined />}
                        onClick={() => openShare(item)}
                      >
                        共享
                      </Button>,
                    ]
                  : []),
                ...(item.can_manage
                  ? [
                      <Popconfirm
                        key="del"
                        title="确定删除该知识条目？"
                        onConfirm={() => handleArticleDelete(item.id)}
                        okText="确认"
                        cancelText="取消"
                      >
                        <Button type="link" size="small" danger icon={<DeleteOutlined />}>
                          删除
                        </Button>
                      </Popconfirm>,
                    ]
                  : []),
              ]}
            >
              <List.Item.Meta
                title={
                  <Space size={4} wrap>
                    <Typography.Text strong>{item.title}</Typography.Text>
                    <Tag color={visibilityMeta[item.visibility || 'private']?.color}>
                      {visibilityMeta[item.visibility || 'private']?.label}
                    </Tag>
                    {item.domain && <Tag color="green">{item.domain}</Tag>}
                    {item.tags?.map((t) => (
                      <Tag key={t} color="blue">
                        {t}
                      </Tag>
                    ))}
                  </Space>
                }
                description={
                  <Space direction="vertical" size={2}>
                    <Typography.Text type="secondary">{item.summary}</Typography.Text>
                    <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                      来源证据 {item.source_count} 条 ·{' '}
                      {dayjs(item.created_at).format('YYYY-MM-DD HH:mm')}
                    </Typography.Text>
                  </Space>
                }
              />
            </List.Item>
          )}
        />
      )}
      {!articlesLoading && articles.length > 0 && articles.length < articlesTotal && (
        <div style={{ textAlign: 'center', marginTop: 12 }}>
          <Button loading={articlesLoadingMore} onClick={loadMoreArticles}>
            加载更多（已显示 {articles.length} / {articlesTotal}）
          </Button>
        </div>
      )}
    </Card>
  );
}
