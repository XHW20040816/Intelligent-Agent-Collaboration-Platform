import { Alert, Form, Input, Modal, Select, Typography } from 'antd';

import { useProjects } from './context';

/** 转交所有权：有排队/执行中的任务时后端 409，需先完成或取消 */
export function TransferModal() {
  const {
    transferOpen,
    setTransferOpen,
    transferTarget,
    setTransferTarget,
    transferUsers,
    transferLoading,
    handleTransfer,
  } = useProjects();

  return (
    <Modal
      title="转交项目"
      open={transferOpen}
      onOk={handleTransfer}
      confirmLoading={transferLoading}
      onCancel={() => setTransferOpen(false)}
      okText="确认转交"
      cancelText="取消"
      okButtonProps={{ danger: true }}
    >
      <Alert
        type="warning"
        showIcon
        style={{ marginBottom: 12 }}
        message="转交后你将失去该项目的管理权"
        description="目标用户需为启用状态；若项目有排队或执行中的任务，需先完成或取消后再转交。"
      />
      <Form layout="vertical">
        <Form.Item label="目标用户" required>
          {transferUsers.length > 0 ? (
            <Select
              showSearch
              optionFilterProp="label"
              placeholder="选择目标用户"
              value={transferTarget || undefined}
              onChange={setTransferTarget}
              options={transferUsers.map((u) => ({
                value: u.id,
                label: `${u.nickname || u.username}（${u.username}）`,
              }))}
            />
          ) : (
            <Input
              placeholder="填写目标用户 ID"
              value={transferTarget}
              onChange={(e) => setTransferTarget(e.target.value)}
            />
          )}
        </Form.Item>
        {transferUsers.length === 0 && (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            非管理员无法列出全部用户，请填写对方的用户 ID；管理员会直接看到用户下拉列表。
          </Typography.Text>
        )}
      </Form>
    </Modal>
  );
}
