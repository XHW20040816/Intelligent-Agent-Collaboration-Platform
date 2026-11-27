import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { App as AntApp, Button, Card, Form, Input, Segmented, Typography } from 'antd';
import { CodeOutlined, LockOutlined, UserOutlined } from '@ant-design/icons';
import { authApi } from './api';

const { Title, Paragraph } = Typography;

type Mode = 'login' | 'register';

export default function Login() {
  const navigate = useNavigate();
  const { message } = AntApp.useApp();
  const [mode, setMode] = useState<Mode>('login');
  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm();

  const handleSubmit = async (values: Record<string, string>) => {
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
      navigate('/', { replace: true });
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '操作失败');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      style={{
        minHeight: '100vh',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        background: '#0f172a',
        padding: 24,
      }}
    >
      <Card style={{ width: 420, borderRadius: 12 }}>
        <div style={{ textAlign: 'center', marginBottom: 20 }}>
          <CodeOutlined style={{ fontSize: 40, color: '#1677ff' }} />
          <Title level={3} style={{ marginTop: 8, marginBottom: 4 }}>
            ARGO IDE
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            使用平台账号登录后查看项目源码
          </Paragraph>
        </div>

        <Segmented
          block
          value={mode}
          onChange={(v) => setMode(v as Mode)}
          options={[
            { label: '登录', value: 'login' },
            { label: '注册', value: 'register' },
          ]}
          style={{ marginBottom: 20 }}
        />

        <Form form={form} layout="vertical" onFinish={handleSubmit} requiredMark={false}>
          <Form.Item
            name="username"
            label="用户名"
            rules={[{ required: true, message: '请输入用户名' }]}
          >
            <Input prefix={<UserOutlined />} placeholder="用户名" autoComplete="username" />
          </Form.Item>
          <Form.Item
            name="password"
            label="密码"
            rules={[{ required: true, message: '请输入密码' }]}
          >
            <Input.Password
              prefix={<LockOutlined />}
              placeholder="密码"
              autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
            />
          </Form.Item>
          {mode === 'register' && (
            <>
              <Form.Item name="nickname" label="昵称">
                <Input placeholder="可选，默认使用用户名" />
              </Form.Item>
              <Form.Item
                name="bootstrapToken"
                label="管理员引导令牌"
                extra="仅当后端配置了 BOOTSTRAP_ADMIN_TOKEN 且你是首个注册用户时需要"
              >
                <Input.Password placeholder="没有可留空" />
              </Form.Item>
            </>
          )}
          <Button type="primary" htmlType="submit" block loading={loading}>
            {mode === 'login' ? '登录' : '注册并登录'}
          </Button>
        </Form>
      </Card>
    </div>
  );
}
