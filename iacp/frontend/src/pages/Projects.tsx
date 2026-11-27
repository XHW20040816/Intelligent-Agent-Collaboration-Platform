import { useEffect, useState, useCallback, useRef } from 'react';
import {
  Card, Table, Button, Space, Upload, Modal, Typography, Tag, Popconfirm, App, Input, Row, Col,
} from 'antd';
import {
  ReloadOutlined, DeleteOutlined, EyeOutlined, FolderAddOutlined, FileZipOutlined, CloudUploadOutlined, CloseOutlined, EditOutlined, CodeOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import type { UploadProps } from 'antd';
import dayjs from 'dayjs';
import { useNavigate } from 'react-router-dom';
import { projectApi } from '../api';
import type { Project, FileInfo } from '../types';

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}


export default function Projects() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [loading, setLoading] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [detailOpen, setDetailOpen] = useState(false);
  const [selected, setSelected] = useState<Project | null>(null);
  const [pendingFiles, setPendingFiles] = useState<File[]>([]);
  const [projectName, setProjectName] = useState('');
  const uploadTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const navigate = useNavigate();
  const { message } = App.useApp();

  const [editingName, setEditingName] = useState<{ id: string; name: string } | null>(null);

  const fetchProjects = useCallback(() => {
    setLoading(true);
    projectApi.list(1, 200)
      .then(setProjects)
      .catch(() => message.error('加载项目列表失败'))
      .finally(() => setLoading(false));
  }, [message]);

  useEffect(() => { fetchProjects(); }, [fetchProjects]);

  const resetUpload = () => {
    setPendingFiles([]);
    setProjectName('');
  };

  const doUpload = async () => {
    if (pendingFiles.length === 0) return;
    setUploading(true);
    const name = projectName.trim() || undefined;
    try {
      const isSingleZip = pendingFiles.length === 1 && pendingFiles[0].name.endsWith('.zip');
      if (isSingleZip) {
        const result = await projectApi.upload(pendingFiles[0], name);
        message.success(`项目 "${result.name}" (${result.file_count} 个文件) 上传成功`);
      } else {
        const result = await projectApi.upload(pendingFiles, name);
        message.success(`项目 "${result.name}" (${result.file_count} 个文件) 上传成功`);
      }
      fetchProjects();
      resetUpload();
    } catch {
      message.error('上传失败');
    } finally {
      setUploading(false);
    }
  };

  const handleBeforeUpload: UploadProps['beforeUpload'] = (_file, fileList) => {
    const files = fileList.map((f) => f as File);
    setPendingFiles(files);

    if (uploadTimer.current) clearTimeout(uploadTimer.current);
    uploadTimer.current = setTimeout(() => {
      // 自动填入文件名作为项目名
      if (files.length === 1) {
        const raw = files[0].name;
        setProjectName((prev) => prev || raw.replace(/\.zip$/i, ''));
      }
    }, 100);

    return false;
  };

  const handleDelete = async (id: string) => {
    try {
      await projectApi.delete(id);
      message.success('项目已删除');
      setProjects((prev) => prev.filter((p) => p.id !== id));
    } catch {
      message.error('删除失败');
    }
  };

  const showDetail = (project: Project) => {
    setSelected(project);
    setDetailOpen(true);
  };

  const handleRename = async () => {
    if (!editingName || !editingName.name.trim()) return;
    try {
      await projectApi.rename(editingName.id, editingName.name.trim());
      message.success('项目名称已更新');
      setEditingName(null);
      fetchProjects();
    } catch {
      message.error('重命名失败');
    }
  };

  const columns: ColumnsType<Project> = [
    {
      title: '项目名称',
      dataIndex: 'name',
      key: 'name',
      ellipsis: true,
      render: (name: string, r: Project) =>
        editingName?.id === r.id ? (
          <Space.Compact style={{ width: '100%' }}>
            <Input
              size="small"
              value={editingName.name}
              onChange={(e) => setEditingName({ ...editingName, name: e.target.value })}
              onPressEnter={handleRename}
              onBlur={handleRename}
              autoFocus
            />
          </Space.Compact>
        ) : (
          <Space size={4}>
            <Typography.Text ellipsis style={{ maxWidth: 200 }}>{name}</Typography.Text>
            <Button
              type="link"
              size="small"
              icon={<EditOutlined />}
              onClick={(e) => { e.stopPropagation(); setEditingName({ id: r.id, name }); }}
              style={{ padding: 0 }}
            />
          </Space>
        ),
    },
    {
      title: '文件数',
      dataIndex: 'file_count',
      key: 'file_count',
      width: 80,
      align: 'center',
    },
    {
      title: '大小',
      key: 'total_size',
      width: 100,
      align: 'right',
      render: (_: unknown, r: Project) => formatSize(r.total_size),
    },
    {
      title: '上传时间',
      dataIndex: 'created_at',
      key: 'created_at',
      width: 170,
      render: (t: string) => dayjs(t).format('YYYY-MM-DD HH:mm:ss'),
    },
    {
      title: '操作',
      key: 'actions',
      width: 180,
      fixed: 'right',
      render: (_: unknown, r: Project) => (
        <Space size={0}>
          <Button type="link" size="small" icon={<CodeOutlined />} onClick={() => navigate(`/ide?project=${r.id}`)}>IDE</Button>
          <Button type="link" size="small" icon={<EyeOutlined />} onClick={() => showDetail(r)}>详情</Button>
          <Popconfirm title="确定删除此项目？文件也将一并删除。" onConfirm={() => handleDelete(r.id)}>
            <Button type="link" size="small" danger icon={<DeleteOutlined />}>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const fileColumns: ColumnsType<FileInfo> = [
    { title: '文件路径', dataIndex: 'path', key: 'path', ellipsis: true },
    { title: '大小', key: 'size', width: 100, render: (_: unknown, r: FileInfo) => formatSize(r.size) },
  ];

  return (
    <>
      <div className="page-art" style={{ backgroundImage: "url('/art/courtyard.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Project Space · 代码与产物的容器</div>
          <h2 className="page-art-title">项目列表</h2>
          <p className="page-art-sub">上传源码、浏览产物；每一座庭院，都是意图落地之处。</p>
        </div>
      </div>

      <Card title="上传项目" style={{ marginBottom: 16 }}>
        <Space direction="vertical" size="middle" style={{ width: '100%' }}>
          <Input
            size="large"
            placeholder="输入项目名称（可选，留空自动生成）"
            value={projectName}
            onChange={(e) => setProjectName(e.target.value)}
            disabled={uploading}
            allowClear
            prefix={projectName ? <Tag color="blue" style={{ marginRight: 4 }}>名称</Tag> : undefined}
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
                <Typography.Text type="secondary" style={{ display: 'block', marginTop: 8, fontSize: 12 }}>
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
                <Typography.Text type="secondary" style={{ display: 'block', marginTop: 8, fontSize: 12 }}>
                  选择 .zip 压缩包，自动解压并保留目录结构
                </Typography.Text>
              </Card>
            </Col>
          </Row>
        </Space>

        {/* 已选择文件摘要 */}
        {pendingFiles.length > 0 && (
          <div style={{
            marginTop: 16, padding: '12px 16px', background: '#eaeedf',
            border: '1px solid #c4cda6', borderRadius: 8,
            display: 'flex', alignItems: 'center', justifyContent: 'space-between',
          }}>
            <Space size="middle">
              <Typography.Text strong>
                已选择 <Tag color="green">{pendingFiles.length}</Tag> 个文件
              </Typography.Text>
              <Typography.Text type="secondary">
                总大小 {formatSize(pendingFiles.reduce((s, f) => s + f.size, 0))}
              </Typography.Text>
              {pendingFiles.length <= 5 && (
                <Typography.Text type="secondary" ellipsis style={{ maxWidth: 300 }}>
                  {pendingFiles.map((f) => (f as any).webkitRelativePath || f.name).join(', ')}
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
      </Card>

      <Card
        title="项目列表"
        extra={
          <Button icon={<ReloadOutlined />} onClick={fetchProjects} loading={loading}>
            刷新
          </Button>
        }
      >
        <Table
          dataSource={projects}
          columns={columns}
          rowKey="id"
          loading={loading}
          pagination={{ pageSize: 20, showTotal: (total) => `共 ${total} 个项目` }}
        />
      </Card>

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
            <Typography.Text strong>文件列表：</Typography.Text>
            <Table
              dataSource={selected.files}
              columns={fileColumns}
              rowKey="path"
              size="small"
              pagination={false}
              style={{ marginTop: 8 }}
            />
          </>
        )}
      </Modal>
    </>
  );
}
