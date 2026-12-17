import { Button, Card, Col, Input, Progress, Row, Space, Tag, Typography, Upload } from 'antd';
import {
  CloudUploadOutlined,
  CloseOutlined,
  FileZipOutlined,
  FolderAddOutlined,
} from '@ant-design/icons';

import { useProjects } from './context';
import { formatSize } from './format';

/** 上传区：目录 / 压缩包两条通道，大文件自动走分片并可续传 */
export function UploadPanel() {
  const {
    projectName,
    setProjectName,
    uploading,
    pendingFiles,
    chunkProgress,
    resetUpload,
    doUpload,
    handleBeforeUpload,
    handleDiscardUpload,
    abortChunkedUpload,
  } = useProjects();

  return (
    <Card title="上传项目" style={{ marginBottom: 16 }}>
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <Input
          size="large"
          placeholder="输入项目名称（可选，留空自动生成）"
          value={projectName}
          onChange={(e) => setProjectName(e.target.value)}
          disabled={uploading}
          allowClear
          prefix={
            projectName ? (
              <Tag color="blue" style={{ marginRight: 4 }}>
                名称
              </Tag>
            ) : undefined
          }
        />

        <Row gutter={16}>
          <Col xs={24} sm={12}>
            <Card size="small" styles={{ body: { textAlign: 'center', padding: 24 } }}>
              <Upload
                directory
                showUploadList={false}
                beforeUpload={handleBeforeUpload}
                disabled={uploading}
              >
                <Button icon={<FolderAddOutlined />} size="large" block disabled={uploading}>
                  选择文件夹
                </Button>
              </Upload>
              <Typography.Text
                type="secondary"
                style={{ display: 'block', marginTop: 8, fontSize: 12 }}
              >
                选择整个项目文件夹，递归包含所有子目录
              </Typography.Text>
            </Card>
          </Col>
          <Col xs={24} sm={12}>
            <Card size="small" styles={{ body: { textAlign: 'center', padding: 24 } }}>
              <Upload
                showUploadList={false}
                beforeUpload={handleBeforeUpload}
                disabled={uploading}
                accept=".zip"
              >
                <Button icon={<FileZipOutlined />} size="large" block disabled={uploading}>
                  上传压缩包
                </Button>
              </Upload>
              <Typography.Text
                type="secondary"
                style={{ display: 'block', marginTop: 8, fontSize: 12 }}
              >
                选择 .zip 压缩包，自动解压并保留目录结构
              </Typography.Text>
              <Typography.Text
                type="secondary"
                style={{ display: 'block', marginTop: 4, fontSize: 12 }}
              >
                超过 20MB 自动分片上传，中断后重选同一文件可续传
              </Typography.Text>
            </Card>
          </Col>
        </Row>
      </Space>

      {/* 已选择文件摘要 */}
      {pendingFiles.length > 0 && (
        <div
          style={{
            marginTop: 16,
            padding: '12px 16px',
            background: '#eaeedf',
            border: '1px solid #c4cda6',
            borderRadius: 8,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
          }}
        >
          <Space size="middle">
            <Typography.Text strong>
              已选择 <Tag color="green">{pendingFiles.length}</Tag> 个文件
            </Typography.Text>
            <Typography.Text type="secondary">
              总大小 {formatSize(pendingFiles.reduce((s, f) => s + f.size, 0))}
            </Typography.Text>
            {pendingFiles.length <= 5 && (
              <Typography.Text type="secondary" ellipsis style={{ maxWidth: 300 }}>
                {pendingFiles
                  .map(
                    (f) =>
                      (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name,
                  )
                  .join(', ')}
              </Typography.Text>
            )}
          </Space>
          <Space>
            <Button
              type="primary"
              icon={<CloudUploadOutlined />}
              onClick={doUpload}
              loading={uploading}
              disabled={pendingFiles.length === 0}
            >
              确认上传
            </Button>
            <Button icon={<CloseOutlined />} onClick={resetUpload} disabled={uploading}>
              取消
            </Button>
          </Space>
        </div>
      )}

      {/* 分片上传进度条：大文件通道才有 */}
      {chunkProgress && (
        <div style={{ marginTop: 12 }}>
          <Progress
            percent={Math.round((chunkProgress.received / chunkProgress.total) * 100)}
            size="small"
            status="active"
            format={() => `${chunkProgress.received}/${chunkProgress.total} 片`}
          />
          <Space size="middle">
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              分片上传中，中断后重新选择同一文件可从断点续传
            </Typography.Text>
            <Button size="small" danger onClick={abortChunkedUpload}>
              取消上传
            </Button>
            <Button size="small" onClick={handleDiscardUpload}>
              放弃并清理
            </Button>
          </Space>
        </div>
      )}
    </Card>
  );
}
