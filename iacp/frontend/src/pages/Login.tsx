import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Button, Card, Form, Input, Segmented, Typography, App } from 'antd';
import { GlobalOutlined, LockOutlined, UserOutlined } from '@ant-design/icons';
import ArgoMark from '../components/ArgoLogo';
import { authApi } from '../api';
import { useI18n } from '../i18n';

type Mode = 'login' | 'register';

export default function Login() {
  const navigate = useNavigate();
  const { message } = App.useApp();
  const { t, lang, toggle } = useI18n();
  const [mode, setMode] = useState<Mode>('login');
  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm();
  const [captcha, setCaptcha] = useState<{ id: string; image: string } | null>(null);
  const [captchaAnswer, setCaptchaAnswer] = useState('');
  const [mfaRequired, setMfaRequired] = useState(false);
  const [mfaCode, setMfaCode] = useState('');

  const loadCaptcha = async () => {
    try {
      const item = await authApi.captcha();
      setCaptcha({ id: item.captcha_id, image: item.image });
      setCaptchaAnswer('');
    } catch {
      setCaptcha(null);
    }
  };

  const handleSubmit = async (values: {
    username: string;
    password: string;
    nickname?: string;
    bootstrapToken?: string;
    email?: string;
  }) => {
    setLoading(true);
    try {
      if (mode === 'login') {
        if (captcha && !captchaAnswer.trim()) {
          message.error('请先填写验证码');
          return;
        }
        if (mfaRequired && !mfaCode.trim()) {
          message.error('请输入动态验证码');
          return;
        }
        await authApi.login(
          values.username,
          values.password,
          captcha ? { captcha_id: captcha.id, captcha_answer: captchaAnswer.trim() } : undefined,
          mfaRequired ? mfaCode.trim() : undefined,
        );
      } else {
        await authApi.register(
          values.username,
          values.password,
          values.nickname,
          values.bootstrapToken,
          values.email,
        );
      }
      message.success(mode === 'login' ? '登录成功' : '注册成功');
      navigate('/dashboard', { replace: true });
    } catch (err) {
      const detail = (
        err as { response?: { data?: { detail?: { code?: string; message?: string } | string } } }
      )?.response?.data?.detail;
      if (mode === 'login') {
        if (detail && typeof detail === 'object' && detail.code === 'captcha_required') {
          if (!captcha) await loadCaptcha();
          message.error('连续登录失败，请输入验证码后重试');
          return;
        }
        if (detail && typeof detail === 'object' && detail.code === 'mfa_required') {
          setMfaRequired(true);
          message.info('该账号已启用多因子认证，请输入验证器动态码');
          return;
        }
        if (captcha) {
          // 验证码一次性，任何一次尝试后都换新题
          await loadCaptcha();
        }
      }
      message.error(
        (typeof detail === 'string' ? detail : detail?.message) || '操作失败，请稍后重试',
      );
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
          {t('login.brandSub')}
          <br />
          {t('login.brandSlogan1')}
        </p>
      </div>

      <div className="login-panel">
        <Card className="login-card" variant="borderless">
          <div className="login-brand">
            <ArgoMark size={28} />
            <div>
              <div className="logo-text" style={{ color: 'var(--charcoal)' }}>
                ARGO
              </div>
              <div className="login-brand-sub">智能体协作平台</div>
            </div>
          </div>

          <div className="login-lang">
            <Button
              size="small"
              icon={<GlobalOutlined />}
              onClick={toggle}
              aria-label={lang === 'zh' ? 'EN 切换到英文' : '中 Switch to Chinese'}
              data-i18n-ignore
            >
              {lang === 'zh' ? 'EN' : '中'}
            </Button>
          </div>

          <Segmented
            block
            value={mode}
            onChange={(v) => setMode(v as Mode)}
            options={[
              { label: t('login.tabLogin'), value: 'login' },
              { label: t('login.tabRegister'), value: 'register' },
            ]}
            style={{ marginBottom: 22 }}
          />

          <Typography.Title level={4} style={{ marginTop: 0, marginBottom: 4 }}>
            {mode === 'login' ? t('login.welcome') : t('login.createAccount')}
          </Typography.Title>
          <Typography.Paragraph type="secondary" style={{ marginBottom: 20, fontSize: 13 }}>
            {mode === 'login' ? t('login.loginHint') : t('login.registerHint')}
          </Typography.Paragraph>

          <Form form={form} layout="vertical" onFinish={handleSubmit} requiredMark={false}>
            <Form.Item
              name="username"
              label={t('login.username')}
              rules={[
                { required: true, message: t('login.usernameRequired') },
                { min: 3, message: t('login.usernameTooShort') },
              ]}
            >
              <Input
                size="large"
                prefix={<UserOutlined />}
                placeholder="admin"
                autoComplete="username"
              />
            </Form.Item>
            {mode === 'register' && (
              <>
                <Form.Item name="nickname" label={t('login.nickname')}>
                  <Input size="large" placeholder={t('login.optional')} />
                </Form.Item>
                <Form.Item
                  name="email"
                  label={t('login.email')}
                  extra={t('login.emailHint')}
                  rules={[{ type: 'email', message: t('login.emailInvalid') }]}
                >
                  <Input size="large" placeholder="you@example.com" />
                </Form.Item>
                <Form.Item
                  name="bootstrapToken"
                  label={t('login.bootstrapToken')}
                  extra={t('login.bootstrapExtra')}
                >
                  <Input.Password size="large" placeholder={t('login.emptyToken')} />
                </Form.Item>
              </>
            )}
            <Form.Item
              name="password"
              label={t('login.password')}
              rules={[
                { required: true, message: t('login.passwordRequired') },
                {
                  min: mode === 'login' ? 6 : 8,
                  message: mode === 'login' ? t('login.passwordTooShort') : t('login.passwordWeak'),
                },
                ...(mode === 'register'
                  ? [
                      {
                        pattern: /^(?=.*[A-Za-z])(?=.*\d).+$/,
                        message: t('login.passwordWeak'),
                      },
                    ]
                  : []),
              ]}
            >
              <Input.Password
                size="large"
                prefix={<LockOutlined />}
                placeholder="••••••"
                autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
              />
            </Form.Item>
            {mode === 'login' && captcha && (
              <div style={{ marginBottom: 18 }}>
                <div style={{ marginBottom: 6, fontSize: 13 }}>安全验证</div>
                <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                  <img
                    src={captcha.image}
                    alt="图形验证码"
                    style={{ height: 44, width: 136, borderRadius: 4, border: '1px solid #d9d9d9' }}
                  />
                  <Input
                    value={captchaAnswer}
                    onChange={(e) => setCaptchaAnswer(e.target.value)}
                    placeholder="验证码"
                    aria-label="验证码答案"
                    maxLength={6}
                    style={{ width: 96 }}
                  />
                  <Button size="small" onClick={loadCaptcha}>
                    换一题
                  </Button>
                </div>
              </div>
            )}
            {mode === 'login' && mfaRequired && (
              <Form.Item label="动态验证码" extra="打开身份验证器 App，输入当前 6 位动态码">
                <Input
                  value={mfaCode}
                  onChange={(e) => setMfaCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
                  placeholder="000000"
                  inputMode="numeric"
                  aria-label="动态验证码"
                  autoComplete="one-time-code"
                />
              </Form.Item>
            )}
            <Button type="primary" htmlType="submit" size="large" block loading={loading}>
              {mode === 'login' ? t('login.submitLogin') : t('login.submitRegister')}
            </Button>
          </Form>

          <div className="login-foot">IACP · Intent-driven Agent Collaboration Platform</div>
        </Card>
      </div>
    </div>
  );
}
