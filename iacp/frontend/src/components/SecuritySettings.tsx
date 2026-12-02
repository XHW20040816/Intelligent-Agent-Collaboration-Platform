import { useEffect, useState } from 'react';
import { Alert, Button, Input, Modal, Space, Tag, Typography, App } from 'antd';
import { authApi } from '../api';

interface Props {
  open: boolean;
  onClose: () => void;
}

export default function SecuritySettings({ open, onClose }: Props) {
  const { message } = App.useApp();
  const [enabled, setEnabled] = useState(false);
  const [setup, setSetup] = useState<{ secret: string; otpauth_uri: string } | null>(null);
  const [code, setCode] = useState('');
  const [loading, setLoading] = useState(false);

  const refresh = async () => {
    try {
      const status = await authApi.mfaStatus();
      setEnabled(status.enabled);
    } catch {
      message.error('读取两步验证状态失败');
    }
  };

  useEffect(() => {
    if (open) {
      setSetup(null);
      setCode('');
      void refresh();
    }
    // refresh 只读取状态，不参与渲染状态闭环
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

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
      </Space>
    </Modal>
  );
}
