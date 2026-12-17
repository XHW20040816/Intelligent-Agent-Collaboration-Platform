import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Empty,
  List,
  Row,
  Select,
  Space,
  Spin,
  Statistic,
  Tag,
  Typography,
} from 'antd';
import dayjs from 'dayjs';
import { ReloadArc as ReloadOutlined } from '../../components/GreekIcons';

import type { KnowledgeIssueType } from '../../types';

import { useKnowledge } from './context';
import { issueMeta, QUALITY_LIMITS } from './meta';

/** 质量检测：空内容 / 过短 / 重复 / 注入指令 / 疑似密钥 */
export function QualityTab() {
  const { quality, qualityLoading, qualityLimit, setQualityLimit, fetchQuality } = useKnowledge();

  return (
    <Card
      extra={
        <Space>
          <Select
            size="small"
            value={qualityLimit}
            style={{ width: 120 }}
            onChange={(v) => setQualityLimit(v)}
            options={QUALITY_LIMITS}
          />
          <Button
            size="small"
            type="primary"
            icon={<ReloadOutlined />}
            loading={qualityLoading}
            onClick={() => fetchQuality()}
          >
            开始检测
          </Button>
        </Space>
      }
    >
      {qualityLoading ? (
        <Spin style={{ display: 'block', margin: '40px auto' }} />
      ) : !quality ? (
        <Empty description="点击「开始检测」检查空内容、过短、重复、注入指令与疑似密钥" />
      ) : (
        <Space direction="vertical" size={16} style={{ width: '100%' }}>
          <Row gutter={[16, 16]}>
            <Col xs={24} sm={8}>
              <Statistic title="可见条目总数" value={quality.total} />
            </Col>
            <Col xs={24} sm={8}>
              <Statistic
                title="本次扫描"
                value={quality.scanned}
                suffix={`/ 上限 ${quality.scan_limit}`}
              />
            </Col>
            <Col xs={24} sm={8}>
              <Statistic
                title="命中问题条目"
                value={quality.flagged}
                valueStyle={{ color: quality.flagged > 0 ? '#b4534b' : '#5c6b4a' }}
              />
            </Col>
          </Row>

          {quality.scanned < quality.total && (
            <Alert
              type="info"
              showIcon
              message={`为控制单次开销，本次只统计了最近 ${quality.scanned} 条（共 ${quality.total} 条可见）。调大扫描上限可覆盖更多条目。`}
            />
          )}

          <div>
            <Typography.Text strong>问题分布</Typography.Text>
            <div style={{ marginTop: 8 }}>
              <Space size={6} wrap>
                {(Object.keys(issueMeta) as KnowledgeIssueType[]).map((key) => (
                  <Tag
                    key={key}
                    color={quality.issue_counts[key] ? issueMeta[key].color : 'default'}
                  >
                    {issueMeta[key].label}: {quality.issue_counts[key] || 0}
                  </Tag>
                ))}
              </Space>
            </div>
          </div>

          <div>
            <Typography.Text strong>重复内容分组（同指纹视为重复）</Typography.Text>
            {quality.duplicates.length === 0 ? (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="未发现重复内容" />
            ) : (
              <List
                data-i18n-ignore
                size="small"
                dataSource={quality.duplicates}
                renderItem={(d) => (
                  <List.Item>
                    <Space size={6} wrap>
                      <Tag style={{ fontFamily: 'monospace' }}>
                        {d.content_hash.slice(0, 12)}...
                      </Tag>
                      <Typography.Text>{d.count} 条内容完全相同</Typography.Text>
                      <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                        {d.article_ids.length} 条条目
                      </Typography.Text>
                    </Space>
                  </List.Item>
                )}
              />
            )}
          </div>

          <div>
            <Typography.Text strong>问题样例（最多 20 条）</Typography.Text>
            {quality.samples.length === 0 ? (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="扫描范围内未发现问题" />
            ) : (
              <List
                data-i18n-ignore
                size="small"
                dataSource={quality.samples}
                renderItem={(s) => (
                  <List.Item>
                    <Space size={6} wrap>
                      <Typography.Text>{s.title || '(无标题)'}</Typography.Text>
                      {s.issues.map((issue) => (
                        <Tag key={issue} color={issueMeta[issue]?.color}>
                          {issueMeta[issue]?.label || issue}
                        </Tag>
                      ))}
                    </Space>
                  </List.Item>
                )}
              />
            )}
          </div>

          <Descriptions size="small" column={1}>
            <Descriptions.Item label="生成时间">
              {dayjs(quality.generated_at).format('YYYY-MM-DD HH:mm:ss')}
            </Descriptions.Item>
          </Descriptions>
        </Space>
      )}
    </Card>
  );
}
