import { Alert, Button, Modal, Space, Table, Tag, Typography } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { ExperimentOutlined, SwapOutlined, ToolOutlined } from '@ant-design/icons';

import type { FileInfo } from '../../types';

import { AclSection } from './AclSection';
import { useProjects } from './context';
import { formatSize } from './format';
import { StatusTag } from './StatusTag';

const fileColumns: ColumnsType<FileInfo> = [
  { title: '文件路径', dataIndex: 'path', key: 'path', ellipsis: true },
  {
    title: '来源节点',
    dataIndex: 'node',
    key: 'node',
    width: 90,
    render: (node?: string, r?: FileInfo) => (
      <Space size={4}>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {node || r?.owners?.[0] || '-'}
        </Typography.Text>
        {r?.conflict && <Tag color="orange">多节点冲突</Tag>}
      </Space>
    ),
  },
  {
    title: '语法',
    dataIndex: 'valid',
    key: 'valid',
    width: 90,
    render: (valid?: boolean, r?: FileInfo) =>
      valid === false ? (
        <Tag color="red" title={r?.syntax_error}>
          语法错误
        </Tag>
      ) : (
        <Tag color="green">OK</Tag>
      ),
  },
  {
    title: '大小',
    key: 'size',
    width: 100,
    render: (_: unknown, r: FileInfo) => formatSize(r.size),
  },
];

/** 项目详情：产物状态、失败/未全验原因、文件列表、ACL */
export function ProjectDetailModal() {
  const {
    selected,
    detailOpen,
    setDetailOpen,
    verifying,
    repairing,
    handleVerify,
    handleRepairBroken,
    openTransfer,
  } = useProjects();

  return (
    <Modal
      title="项目详情"
      open={detailOpen}
      onCancel={() => setDetailOpen(false)}
      footer={null}
      width={700}
    >
      {selected && (
        <>
          <Typography.Paragraph>
            <Typography.Text strong>ID：</Typography.Text>
            {selected.id}
          </Typography.Paragraph>
          <Typography.Paragraph>
            <Typography.Text strong>描述：</Typography.Text>
            {selected.description || '-'}
          </Typography.Paragraph>
          <Typography.Paragraph>
            <Typography.Text strong>文件总数：</Typography.Text>
            {selected.file_count} 个，总计 {formatSize(selected.total_size)}
          </Typography.Paragraph>

          <Typography.Paragraph>
            <Typography.Text strong>产物状态：</Typography.Text>
            <StatusTag
              status={selected.status}
              degraded={(selected.verify?.degraded?.length || 0) > 0}
            />
            {selected.status_detail?.verify_stale && (
              <Tag color="warning" style={{ marginLeft: 4 }} title="文件改动后未重新验证">
                结论已过期
              </Tag>
            )}
            {selected.status_detail?.message && (
              <Typography.Text type="secondary" style={{ marginLeft: 8 }}>
                {selected.status_detail.message}
              </Typography.Text>
            )}
            <Button
              size="small"
              icon={<ExperimentOutlined />}
              loading={verifying}
              style={{ marginLeft: 12 }}
              onClick={() => handleVerify(selected.id)}
            >
              重新验证
            </Button>
            <Button
              size="small"
              icon={<SwapOutlined />}
              style={{ marginLeft: 8 }}
              onClick={() => openTransfer(selected)}
            >
              转交
            </Button>
          </Typography.Paragraph>

          {/* 半成品：说清楚哪些节点没完成、为什么 */}
          {selected.status === 'partial' &&
            (selected.status_detail?.failed_nodes?.length || 0) > 0 && (
              <Alert
                type="warning"
                showIcon
                style={{ marginBottom: 12 }}
                message="这是半成品项目：任务中断，已完成节点的代码已保留"
                description={
                  <div style={{ fontSize: 12 }}>
                    {selected.status_detail?.failed_nodes?.map((f) => (
                      <div key={f.node}>
                        节点 {f.node}（{f.description}）失败：{f.error || '未知原因'}
                      </div>
                    ))}
                  </div>
                }
              />
            )}

          {/* 编译未通过：把沙箱结论和具体错误摆出来，而不是含糊的"已完成" */}
          {selected.status === 'broken' && (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              message="验证未通过：文件都在，但编译或测试没过"
              description={
                <div style={{ fontSize: 12, maxHeight: 180, overflow: 'auto' }}>
                  {(selected.status_detail?.legacy_broken_files?.length || 0) > 0 && (
                    <div style={{ marginBottom: 6, color: '#d46b08' }}>
                      其中 {selected.status_detail!.legacy_broken_files!.length}{' '}
                      个是历史文件（不是本次任务的产物， 自动修复不会处理）：
                      {selected.status_detail!.legacy_broken_files!.join('、')}
                    </div>
                  )}
                  {(selected.verify?.stages || [])
                    .filter((s) => !s.ok)
                    .flatMap((s) =>
                      (s.errors || []).map((e) => (
                        <div key={`${s.name}-${e}`} style={{ whiteSpace: 'pre-wrap' }}>
                          [{s.name}] {e}
                        </div>
                      )),
                    )}
                  {(!selected.verify?.stages || selected.verify.stages.every((s) => s.ok)) &&
                    (selected.verify?.errors || []).map((e) => (
                      <div key={e} style={{ whiteSpace: 'pre-wrap' }}>
                        {e}
                      </div>
                    ))}
                </div>
              }
            />
          )}

          {/* 编译未通过且坏文件是本任务产出的：给一条"只重跑这些节点"的路 */}
          {selected.status === 'broken' &&
            (selected.status_detail?.broken_nodes?.length || 0) > 0 && (
              <Space style={{ marginBottom: 12 }}>
                <Button
                  type="primary"
                  danger
                  size="small"
                  icon={<ToolOutlined />}
                  loading={repairing}
                  onClick={() => handleRepairBroken(selected.status_detail?.task_id)}
                >
                  自动修复（只重跑 {selected.status_detail?.broken_nodes?.length} 个节点）
                </Button>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  会带着编译错误重新生成：
                  {selected.status_detail?.broken_files?.slice(0, 3).join('、') || '相关文件'}
                </Typography.Text>
              </Space>
            )}

          {/* 验证强度不足：编译过了，但没做类型检查之类，不能算"验证通过" */}
          {(selected.verify?.degraded?.length || 0) > 0 && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message="编译通过，但未完成完整验证"
              description={
                /* v8 ignore next 2 */
                (selected.verify?.degraded || []).join('；')
              }
            />
          )}

          <Typography.Text strong>文件列表：</Typography.Text>
          <Table
            dataSource={selected.files}
            columns={fileColumns}
            rowKey="path"
            size="small"
            pagination={false}
            style={{ marginTop: 8 }}
          />

          <AclSection />
        </>
      )}
    </Modal>
  );
}
