import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Button, Card, Form, Input, Segmented, Typography, App } from 'antd';
import { LockOutlined, UserOutlined } from '@ant-design/icons';
import ArgoMark from '../components/ArgoLogo';
import { authApi } from '../api';

type Mode = 'login' | 'register';

export default function Login() {
  const navigate = useNavigate();
  const { message } = App.useApp();
  const [mode, setMode] = useState<Mode>('login');
  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm();

  const handleSubmit = async (values: {
    username: string;
    password: string;
    nickname?: string;
    bootstrapToken?: string;
  }) => {
    setLoading(true);
    try {
      if (mode === 'login') {
        await authApi.login(values.username, values.password);
      } else {
        await authApi.register(
          values.username,
          values.password,
          values.nickname,
          values.bootstrapToken,
        );
      }
      message.success(mode === 'login' ? '登录成功' : '注册成功');
      navigate('/dashboard', { replace: true });
    } catch (err: any) {
      message.error(err?.response?.data?.detail || '操作失败，请稍后重试');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="login-page">
      <div className="login-hero">
        <div className="login-hero-mark">
          <ArgoMark size={44} />
        </div>
        <div className="login-hero-kicker">ARGO · IACP</div>
        <h1 className="login-hero-title">阿尔戈号</h1>
        <p className="login-hero-sub">
          意图驱动的多智能体协同编程平台
          <br />
          以自然语言为舵，令众智能体同舟共济。
        </p>
      </div>

      <div className="login-panel">
        <Card className="login-card" variant="borderless">
          <div className="login-brand">
            <ArgoMark size={28} />
            <div>
              <div className="logo-text" style={{ color: 'var(--charcoal)' }}>ARGO</div>
              <div className="login-brand-sub">智能体协作平台</div>
            </div>
          </div>

          <Segmented
            block
            value={mode}
            onChange={(v) => setMode(v as Mode)}
            options={[
              { label: '登录', value: 'login' },
              { label: '注册', value: 'register' },
            ]}
            style={{ marginBottom: 22 }}
          />

          <Typography.Title level={4} style={{ marginTop: 0, marginBottom: 4 }}>
            {mode === 'login' ? '欢迎归来' : '创建账户'}
          </Typography.Title>
          <Typography.Paragraph type="secondary" style={{ marginBottom: 20, fontSize: 13 }}>
            {mode === 'login'
              ? '请使用账户登录以继续。'
              : '首个注册用户将成为管理员（如后端配置了引导令牌需一并填写），之后注册的均为普通用户。'}
          </Typography.Paragraph>

          <Form form={form} layout="vertical" onFinish={handleSubmit} requiredMark={false}>
            <Form.Item
              name="username"
              label="用户名"
              rules={[{ required: true, message: '请输入用户名' }, { min: 3, message: '至少 3 个字符' }]}
            >
              <Input size="large" prefix={<UserOutlined />} placeholder="admin" autoComplete="username" />
            </Form.Item>
            {mode === 'register' && (
              <>
                <Form.Item name="nickname" label="昵称">
                  <Input size="large" placeholder="可选" />
                </Form.Item>
                <Form.Item
                  name="bootstrapToken"
                  label="管理员引导令牌"
                  extra="仅当后端配置了 BOOTSTRAP_ADMIN_TOKEN 且你是首个注册用户时需要"
                >
                  <Input.Password size="large" placeholder="没有可留空" />
                </Form.Item>
              </>
            )}
            <Form.Item
              name="password"
              label="密码"
              rules={[{ required: true, message: '请输入密码' }, { min: 6, message: '至少 6 个字符' }]}
            >
              <Input.Password
                size="large"
                prefix={<LockOutlined />}
                placeholder="••••••"
                autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
              />
            </Form.Item>
            <Button type="primary" htmlType="submit" size="large" block loading={loading}>
              {mode === 'login' ? '登 录' : '创建并登录'}
            </Button>
          </Form>

          <div className="login-foot">IACP · Intent-driven Agent Collaboration Platform</div>
        </Card>
      </div>
    </div>
  );
}
