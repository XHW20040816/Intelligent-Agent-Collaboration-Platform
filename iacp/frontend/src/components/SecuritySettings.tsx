import { useEffect, useState } from 'react';
import { Alert, Button, Divider, Input, Modal, Space, Tag, Typography, App } from 'antd';
import { authApi, tokenStore } from '../api';

interface Props {
  open: boolean;
  onClose: () => void;
}

export default function SecuritySettings({ open, onClose }: Props) {
  const { message, modal } = App.useApp();
  const [enabled, setEnabled] = useState(false);
  const [setup, setSetup] = useState<{ secret: string; otpauth_uri: string } | null>(null);
  const [code, setCode] = useState('');
  const [loading, setLoading] = useState(false);
  const [currentPwd, setCurrentPwd] = useState('');
  const [newPwd, setNewPwd] = useState('');
  const [confirmPwd, setConfirmPwd] = useState('');
  // TOTP 恢复码：余量常驻展示，明文只在生成后的一次响应里展示
  const [recoveryCodes, setRecoveryCodes] = useState<string[]>([]);
  const [recoveryRemaining, setRecoveryRemaining] = useState<number | null>(null);
  const [recoveryLoading, setRecoveryLoading] = useState(false);

  const refresh = async () => {
    try {
      const status = await authApi.mfaStatus();
      setEnabled(status.enabled);
    } catch {
      message.error('读取两步验证状态失败');
    }
  };

  const refreshRecovery = async () => {
    try {
      const status = await authApi.recoveryCodesStatus();
      setRecoveryRemaining(status.remaining);
    } catch {
      // 未启用/接口不可用时余量未知，不阻塞其他安全设置
      setRecoveryRemaining(null);
    }
  };

  useEffect(() => {
    if (open) {
      setSetup(null);
      setCode('');
      setRecoveryCodes([]);
      void refresh();
      void refreshRecovery();
    }
    // refresh 只读取状态，不参与渲染状态闭环
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const generateRecovery = () => {
    modal.confirm({
      title: '生成新的恢复码？',
      content: '新恢复码生成后，之前未使用的恢复码会全部作废；明文仅展示这一次，请立即保存。',
      okText: '生成',
      cancelText: '取消',
      onOk: async () => {
        setRecoveryLoading(true);
        try {
          const data = await authApi.generateRecoveryCodes();
          setRecoveryCodes(data.codes || []);
          setRecoveryRemaining(data.count ?? (data.codes || []).length);
          message.success(`已生成 ${data.count ?? (data.codes || []).length} 个恢复码`);
        } catch (err) {
          message.error(
            (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
              '生成恢复码失败',
          );
        } finally {
          setRecoveryLoading(false);
        }
      },
    });
  };

  const startSetup = async () => {
    setLoading(true);
    try {
      const result = await authApi.mfaSetup();
      setSetup({ secret: result.secret, otpauth_uri: result.otpauth_uri });
    } catch (err) {
      message.error(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
          '生成密钥失败',
      );
    } finally {
      setLoading(false);
    }
  };

  const changePassword = async () => {
    if (newPwd !== confirmPwd) {
      message.error('两次输入的新密码不一致');
      return;
    }
    if (newPwd.length < 8 || !/[A-Za-z]/.test(newPwd) || !/\d/.test(newPwd)) {
      message.error('新密码至少 8 位，且需包含字母和数字');
      return;
    }
    setLoading(true);
    try {
      await authApi.changePassword(currentPwd, newPwd);
      message.success('密码已修改，请重新登录');
      tokenStore.clear();
      onClose();
      window.location.href = '/login';
    } catch (err) {
      message.error(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
          '修改密码失败',
      );
    } finally {
      setLoading(false);
    }
  };

  const confirm = async (action: 'enable' | 'disable') => {
    if (!/^\d{6}$/.test(code)) {
      message.error('请输入 6 位动态码');
      return;
    }
    setLoading(true);
    try {
      if (action === 'enable') {
        await authApi.mfaEnable(code);
        message.success('两步验证已启用，下次登录需要动态码');
      } else {
        await authApi.mfaDisable(code);
        message.success('两步验证已关闭');
      }
      setCode('');
      setSetup(null);
      await refresh();
    } catch (err) {
      message.error(
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ||
          '操作失败',
      );
    } finally {
      setLoading(false);
    }
  };

  return (
    <Modal
      title="账户安全 · 多因子认证（TOTP）"
      open={open}
      onCancel={onClose}
      footer={null}
      destroyOnClose
    >
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <div>当前状态： {enabled ? <Tag color="green">已启用</Tag> : <Tag>未启用</Tag>}</div>
        {!enabled && !setup && (
          <>
            <Typography.Paragraph type="secondary">
              使用 Google Authenticator、Microsoft Authenticator 或 1Password 等 TOTP
              应用扫描/录入密钥。
            </Typography.Paragraph>
            <Button type="primary" loading={loading} onClick={startSetup}>
              生成密钥
            </Button>
          </>
        )}
        {!enabled && setup && (
          <>
            <Alert
              type="info"
              showIcon
              message="在验证器 App 中手动添加以下密钥（每 30 秒生成 6 位动态码）"
            />
            <Typography.Paragraph
              copyable={{ text: setup.secret }}
              code
              style={{ wordBreak: 'break-all' }}
            >
              {setup.secret}
            </Typography.Paragraph>
            <Typography.Paragraph
              copyable={{ text: setup.otpauth_uri }}
              type="secondary"
              style={{ wordBreak: 'break-all' }}
            >
              {setup.otpauth_uri}
            </Typography.Paragraph>
            <Input
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
              placeholder="输入 App 显示的 6 位动态码"
              inputMode="numeric"
              aria-label="启用动态码"
            />
            <Button type="primary" loading={loading} onClick={() => confirm('enable')}>
              验证并启用
            </Button>
          </>
        )}
        {enabled && (
          <>
            <Typography.Paragraph type="secondary">
              关闭两步验证需输入当前动态码；关闭后登录不再校验第二因子。
            </Typography.Paragraph>
            <Input
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
              placeholder="输入 6 位动态码"
              inputMode="numeric"
              aria-label="关闭动态码"
            />
            <Button danger loading={loading} onClick={() => confirm('disable')}>
              关闭两步验证
            </Button>
          </>
        )}
        <Divider orientation="left">TOTP 恢复码</Divider>
        {enabled ? (
          <>
            <Space size={12} wrap>
              <span>
                剩余可用：
                {recoveryRemaining === null ? (
                  <Tag>未知</Tag>
                ) : (
                  <Tag color={recoveryRemaining > 0 ? 'blue' : 'warning'}>
                    {recoveryRemaining} 个
                  </Tag>
                )}
              </span>
              <Button onClick={generateRecovery} loading={recoveryLoading}>
                生成 / 重置恢复码
              </Button>
            </Space>
            <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
              验证器丢失时，可在登录页改用「用户名 + 密码 +
              恢复码」完成登录；每个恢复码只能使用一次。
            </Typography.Paragraph>
            {recoveryCodes.length > 0 && (
              <>
                <Alert
                  type="warning"
                  showIcon
                  message="请立即保存，关闭弹窗后将无法再次查看这组恢复码"
                />
                <div
                  style={{
                    display: 'grid',
                    gridTemplateColumns: 'repeat(2, minmax(0, 1fr))',
                    gap: 8,
                  }}
                >
                  {recoveryCodes.map((item) => (
                    <Typography.Text key={item} code copyable>
                      {item}
                    </Typography.Text>
                  ))}
                </div>
                <Button size="small" onClick={() => setRecoveryCodes([])}>
                  我已保存，隐藏
                </Button>
              </>
            )}
          </>
        ) : (
          <Alert
            type="info"
            showIcon
            message="先启用两步验证，再生成恢复码"
            description="恢复码用于 TOTP 验证器丢失时登录；未启用两步验证时生成恢复码没有意义。"
          />
        )}
        <Divider orientation="left">修改登录密码</Divider>
        <Input.Password
          value={currentPwd}
          onChange={(e) => setCurrentPwd(e.target.value)}
          placeholder="当前密码"
          aria-label="当前密码"
          autoComplete="current-password"
        />
        <Input.Password
          value={newPwd}
          onChange={(e) => setNewPwd(e.target.value)}
          placeholder="新密码（至少 8 位，含字母和数字）"
          aria-label="新密码"
          autoComplete="new-password"
        />
        <Input.Password
          value={confirmPwd}
          onChange={(e) => setConfirmPwd(e.target.value)}
          placeholder="再次输入新密码"
          aria-label="确认新密码"
          autoComplete="new-password"
        />
        <Button
          type="primary"
          loading={loading}
          disabled={!currentPwd || !newPwd || !confirmPwd}
          onClick={changePassword}
        >
          修改密码
        </Button>
      </Space>
    </Modal>
  );
}
