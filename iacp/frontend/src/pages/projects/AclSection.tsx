import { Button, Divider, Popconfirm, Space, Table, Tag, Typography } from 'antd';
import dayjs from 'dayjs';

import type { ProjectAclItem } from '../../types';

import { useProjects } from './context';

/** 资源级 ACL：只读展示，授权/撤销走 API */
export function AclSection() {
  const { selected, aclItems, aclLoading, aclError, loadAcl, openAclGrant, handleRevokeAcl } =
    useProjects();

  if (!selected) return null;

  return (
    <>
      <Divider plain style={{ margin: '16px 0 8px' }}>
        项目访问授权 (ACL)
      </Divider>
      <Space wrap style={{ marginBottom: 8 }}>
        <Button size="small" loading={aclLoading} onClick={() => loadAcl(selected.id)}>
          {aclItems === null ? '加载授权列表' : '刷新授权列表'}
        </Button>
        <Button size="small" onClick={() => openAclGrant(selected)}>
          新增授权
        </Button>
        {aclError && (
          <Typography.Text type="danger" style={{ fontSize: 12 }}>
            {aclError}
          </Typography.Text>
        )}
      </Space>
      {aclItems !== null &&
        (aclItems.length === 0 ? (
          <Typography.Text type="secondary">
            暂无额外授权：owner 与管理员始终可访问该项目
          </Typography.Text>
        ) : (
          <Table
            dataSource={aclItems}
            rowKey="id"
            size="small"
            pagination={false}
            columns={[
              {
                title: '类型',
                dataIndex: 'grantee_type',
                key: 'grantee_type',
                width: 80,
                render: (v: string) => (
                  <Tag color={v === 'role' ? 'purple' : 'blue'}>
                    {v === 'role' ? '角色' : '用户'}
                  </Tag>
                ),
              },
              { title: '被授权方', dataIndex: 'grantee_id', key: 'grantee_id' },
              {
                title: '权限',
                dataIndex: 'perm',
                key: 'perm',
                width: 90,
                render: (v: string) => (
                  <Tag color={v === 'manage' ? 'red' : v === 'write' ? 'orange' : 'green'}>{v}</Tag>
                ),
              },
              {
                title: '可执行操作',
                dataIndex: 'actions',
                key: 'actions_scope',
                width: 200,
                render: (v: string[] | undefined) =>
                  v && v.length ? (
                    <Space size={[0, 4]} wrap>
                      {v.map((a) => (
                        <Tag key={a} color="geekblue" style={{ marginInlineEnd: 0 }}>
                          {a}
                        </Tag>
                      ))}
                    </Space>
                  ) : (
                    <Typography.Text type="secondary">全部</Typography.Text>
                  ),
              },
              {
                title: '生效窗口',
                key: 'window',
                width: 170,
                render: (_: unknown, row: ProjectAclItem) => {
                  const expired = !!row.expires_at && dayjs(row.expires_at).isBefore(dayjs());
                  const pending = !!row.not_before && dayjs(row.not_before).isAfter(dayjs());
                  if (expired)
                    return (
                      <Tag color="default">
                        已过期 {dayjs(row.expires_at).format('MM-DD HH:mm')}
                      </Tag>
                    );
                  if (pending)
                    return (
                      <Tag color="gold">
                        {`${dayjs(row.not_before).format('MM-DD HH:mm')} 起生效`}
                      </Tag>
                    );
                  return (
                    <Tag color="green">
                      {row.expires_at
                        ? `${dayjs(row.expires_at).format('MM-DD HH:mm')} 到期`
                        : '长期有效'}
                    </Tag>
                  );
                },
              },
              {
                title: '操作',
                key: 'actions',
                width: 80,
                render: (_: unknown, row: ProjectAclItem) => (
                  <Popconfirm
                    title={`撤销 ${row.grantee_id} 的 ${row.perm} 授权？`}
                    onConfirm={() => handleRevokeAcl(row.id)}
                    okText="确认"
                    cancelText="取消"
                  >
                    <Button type="link" size="small" danger>
                      撤销
                    </Button>
                  </Popconfirm>
                ),
              },
            ]}
          />
        ))}
    </>
  );
}
