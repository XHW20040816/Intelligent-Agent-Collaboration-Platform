import { Button, Card, Input, Popconfirm, Space, Table, Typography } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import dayjs from 'dayjs';
import {
  CodeOutlined,
  DeleteOutlined,
  EditOutlined,
  EyeOutlined,
  ReloadOutlined,
} from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';

import type { Project } from '../../types';

import { useProjects } from './context';
import { formatSize } from './format';
import { StatusTag } from './StatusTag';

/** 项目列表：行内改名、IDE 跳转、详情、删除 */
export function ProjectTableCard() {
  const {
    projects,
    loading,
    fetchProjects,
    editingName,
    setEditingName,
    handleRename,
    handleDelete,
    showDetail,
  } = useProjects();
  const navigate = useNavigate();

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
            <Typography.Text ellipsis style={{ maxWidth: 200 }}>
              {name}
            </Typography.Text>
            <Button
              type="link"
              size="small"
              icon={<EditOutlined />}
              onClick={(e) => {
                e.stopPropagation();
                setEditingName({ id: r.id, name });
              }}
              style={{ padding: 0 }}
            />
          </Space>
        ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 110,
      align: 'center',
      render: (s: string, r: Project) => (
        <StatusTag status={s} degraded={(r.verify?.degraded?.length || 0) > 0} />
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
          <Button
            type="link"
            size="small"
            icon={<CodeOutlined />}
            onClick={() => navigate(`/ide?project=${r.id}`)}
          >
            IDE
          </Button>
          <Button type="link" size="small" icon={<EyeOutlined />} onClick={() => showDetail(r)}>
            详情
          </Button>
          <Popconfirm
            title="确定删除此项目？文件也将一并删除。"
            onConfirm={() => handleDelete(r.id)}
          >
            <Button type="link" size="small" danger icon={<DeleteOutlined />}>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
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
  );
}
