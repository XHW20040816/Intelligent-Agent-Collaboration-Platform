import { Tag, Typography } from 'antd';
import dayjs from 'dayjs';

import type { KnowledgeDoc, SearchResult } from './context';

/** 证据正文块：元信息（Agent/描述）+ 正文 + 索引时间，三处列表复用 */
export function EvidenceBlock({ doc }: { doc: KnowledgeDoc | SearchResult }) {
  const agentType = doc.metadata?.agent_type || '';
  const description = doc.metadata?.description || '';

  return (
    <div>
      {(agentType || description) && (
        <div
          style={{
            marginBottom: 4,
            display: 'flex',
            gap: 6,
            flexWrap: 'wrap',
            alignItems: 'center',
          }}
        >
          {agentType && <Tag color="purple">{agentType}</Tag>}
          {description && (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {description.length > 80 ? description.slice(0, 80) + '...' : description}
            </Typography.Text>
          )}
        </div>
      )}
      <pre
        tabIndex={0}
        style={{
          background: '#f3eee2',
          padding: '8px 12px',
          borderRadius: 6,
          fontSize: 12,
          maxHeight: 200,
          overflow: 'auto',
          whiteSpace: 'pre-wrap',
          margin: 0,
          border: '1px solid #e0d8c5',
        }}
      >
        {doc.document}
      </pre>
      {doc.metadata?.indexed_at && (
        <Typography.Text type="secondary" style={{ fontSize: 11 }}>
          索引时间: {dayjs(doc.metadata.indexed_at).format('YYYY-MM-DD HH:mm:ss')}
        </Typography.Text>
      )}
    </div>
  );
}
