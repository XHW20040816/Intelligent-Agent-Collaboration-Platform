import { Form, Input, Modal, Select, Typography } from 'antd';

import { useProjects } from './context';

/** 新增授权：owner/管理员可写，后端会校验被授权用户或角色是否存在 */
export function AclGrantModal() {
  const {
    aclGrantOpen,
    setAclGrantOpen,
    aclGrantLoading,
    handleGrantAcl,
    aclGrantType,
    setAclGrantType,
    aclGrantGrantee,
    setAclGrantGrantee,
    aclGrantPerm,
    setAclGrantPerm,
    aclGrantActions,
    setAclGrantActions,
    aclGrantStart,
    setAclGrantStart,
    aclGrantExpires,
    setAclGrantExpires,
    aclGrantUsers,
    aclGrantRoles,
  } = useProjects();

  return (
    <Modal
      title="新增项目授权"
      open={aclGrantOpen}
      onOk={handleGrantAcl}
      confirmLoading={aclGrantLoading}
      onCancel={() => setAclGrantOpen(false)}
      okText="授权"
      cancelText="取消"
    >
      <Form layout="vertical">
        <Form.Item label="授权对象类型">
          <Select
            value={aclGrantType}
            onChange={(value: 'user' | 'role') => {
              setAclGrantType(value);
              setAclGrantGrantee('');
            }}
            options={[
              { value: 'user', label: '用户' },
              { value: 'role', label: '角色' },
            ]}
          />
        </Form.Item>
        <Form.Item label={aclGrantType === 'user' ? '用户' : '角色'} required>
          {aclGrantType === 'user' && aclGrantUsers.length > 0 ? (
            <Select
              showSearch
              optionFilterProp="label"
              placeholder="选择用户"
              value={aclGrantGrantee || undefined}
              onChange={setAclGrantGrantee}
              options={aclGrantUsers.map((u) => ({
                value: u.id,
                label: `${u.nickname || u.username}（${u.username}）`,
              }))}
            />
          ) : aclGrantType === 'role' && aclGrantRoles.length > 0 ? (
            <Select
              showSearch
              optionFilterProp="label"
              placeholder="选择角色"
              value={aclGrantGrantee || undefined}
              onChange={setAclGrantGrantee}
              options={aclGrantRoles.map((r) => ({
                value: r.name,
                label: `${r.label || r.name}（${r.name}）`,
              }))}
            />
          ) : (
            <Input
              placeholder={aclGrantType === 'user' ? '目标用户 ID' : '角色标识，如 reviewer'}
              value={aclGrantGrantee}
              onChange={(e) => setAclGrantGrantee(e.target.value)}
            />
          )}
        </Form.Item>
        <Form.Item label="权限">
          <Select
            value={aclGrantPerm}
            onChange={setAclGrantPerm}
            options={[
              { value: 'read', label: 'read · 只读' },
              { value: 'write', label: 'write · 读写' },
              { value: 'manage', label: 'manage · 可管理授权' },
            ]}
          />
        </Form.Item>
        <Form.Item
          label="可执行操作（留空为该权限下的全部操作）"
          extra="只给必要操作：例如仅勾选 file:write，被授权方可以改文件但不能删项目。"
        >
          <Select
            mode="multiple"
            allowClear
            placeholder="全部操作"
            value={aclGrantActions}
            onChange={(value: string[]) => setAclGrantActions(value)}
            options={[
              { value: 'project:read', label: 'project:read · 查看项目' },
              { value: 'file:read', label: 'file:read · 读取/下载文件' },
              { value: 'file:write', label: 'file:write · 修改文件' },
              { value: 'verify:run', label: 'verify:run · 触发验证' },
              { value: 'project:update', label: 'project:update · 改名等更新' },
              { value: 'acl:manage', label: 'acl:manage · 管理授权' },
              { value: 'project:delete', label: 'project:delete · 删除项目' },
              { value: 'project:transfer', label: 'project:transfer · 转交所有权' },
              { value: 'file:*', label: 'file:* · 文件读写的全部操作' },
            ]}
          />
        </Form.Item>
        <Form.Item label="生效时间（留空为立即生效）">
          <Input
            type="datetime-local"
            value={aclGrantStart}
            onChange={(e) => setAclGrantStart(e.target.value)}
          />
        </Form.Item>
        <Form.Item label="过期时间（留空为长期）">
          <Input
            type="datetime-local"
            value={aclGrantExpires}
            onChange={(e) => setAclGrantExpires(e.target.value)}
          />
        </Form.Item>
        {aclGrantStart &&
          aclGrantExpires &&
          new Date(aclGrantStart) >= new Date(aclGrantExpires) && (
            <Typography.Text type="danger" style={{ fontSize: 12 }}>
              生效时间必须早于过期时间，否则后端会拒绝保存。
            </Typography.Text>
          )}
        {(aclGrantType === 'user' ? aclGrantUsers.length === 0 : aclGrantRoles.length === 0) && (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            非管理员无法列出全部用户/角色，请填写用户 ID 或角色标识；后端会校验其是否存在。
          </Typography.Text>
        )}
      </Form>
    </Modal>
  );
}
