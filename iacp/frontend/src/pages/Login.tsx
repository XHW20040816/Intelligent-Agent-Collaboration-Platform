import { useMemo, useState } from 'react';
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
  // 验证器丢失时的备用通道：用户名 + 密码 + 一次性恢复码
  const [useRecovery, setUseRecovery] = useState(false);
  const [recoveryCode, setRecoveryCode] = useState('');

  // 登录卡片固定不动：原先这里用 mousemove + rAF 写入 --mx/--my 驱动卡片
  // 3D 俯仰，鼠标一动整块表单跟着晃、字还会发虚。已整体移除，卡片保持正对。

  // 金色浮尘粒子：确定性伪随机（避免每次渲染闪变），上浮 + 横向摇曳
  const particles = useMemo(() => {
    const rand = (seed: number) => {
      const x = Math.sin(seed * 127.1 + 311.7) * 43758.5453;
      return x - Math.floor(x);
    };
    return Array.from({ length: 26 }, (_, i) => ({
      x: rand(i + 1) * 100,
      size: 2 + rand(i + 7) * 3.5,
      dur: 11 + rand(i + 13) * 14,
      delay: -rand(i + 17) * 20,
      sway: 14 + rand(i + 23) * 26,
      opacity: 0.25 + rand(i + 29) * 0.5,
    }));
  }, []);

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
        if (useRecovery) {
          if (!recoveryCode.trim()) {
            message.error('请输入恢复码');
            return;
          }
          await authApi.recoveryLogin(values.username, values.password, recoveryCode.trim());
        } else {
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
        }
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
          // 恢复码登录同样受风控约束，但恢复码请求不携带图形验证码：
          // 必须切回密码登录，否则验证码区块被隐藏、用户无路可走。
          if (useRecovery) {
            setUseRecovery(false);
            setRecoveryCode('');
          }
          if (!captcha) await loadCaptcha();
          message.error(
            useRecovery
              ? '恢复码登录触发风控，请改用密码 + 图形验证码登录'
              : '连续登录失败，请输入验证码后重试',
          );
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
      <div className="login-stage-clip" aria-hidden="true">
        <div className="login-stage" />
        <div className="login-rays" />
        <div className="login-particles">
          {particles.map((p, i) => (
            <span
              key={i}
              style={
                {
                  left: `${p.x}%`,
                  width: p.size,
                  height: p.size,
                  animationDuration: `${p.dur}s`,
                  animationDelay: `${p.delay}s`,
                  '--sway': `${p.sway}px`,
                  opacity: p.opacity,
                } as React.CSSProperties
              }
            />
          ))}
        </div>
        <div className="login-haze" />
      </div>

      <header className="login-topbar">
        <div className="login-brand">
          <ArgoMark size={34} />
          <div>
            <div className="login-brand-text">ARGO</div>
            <div className="login-brand-sub">阿尔戈号 · 智能体协作平台</div>
          </div>
        </div>
        <Button
          size="small"
          icon={<GlobalOutlined />}
          onClick={toggle}
          aria-label={lang === 'zh' ? 'EN 切换到英文' : '中 Switch to Chinese'}
          data-i18n-ignore
        >
          {lang === 'zh' ? 'EN' : '中'}
        </Button>
      </header>

      <main className="login-hero">
        <div className="login-hero-kicker">IACP · Intent-driven Agent Collaboration</div>
        <h1 className="login-hero-title">阿尔戈号</h1>
        <p className="login-hero-sub">
          {t('login.brandSub')}
          <br />
          {t('login.brandSlogan1')}
        </p>
      </main>

      <div className="login-panel">
        <Card className="login-card" variant="borderless">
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
            {mode === 'login' && (
              <div style={{ marginTop: -8, marginBottom: 14, textAlign: 'right' }}>
                <Typography.Link
                  onClick={() => {
                    setUseRecovery((v) => !v);
                    setMfaRequired(false);
                    setRecoveryCode('');
                  }}
                >
                  {useRecovery ? t('login.otpToggle') : t('login.recoveryToggle')}
                </Typography.Link>
              </div>
            )}
            {mode === 'login' && captcha && !useRecovery && (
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
            {mode === 'login' && mfaRequired && !useRecovery && (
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
            {mode === 'login' && useRecovery && (
              <Form.Item
                label="恢复码"
                extra="输入安全设置中生成的一次性恢复码（格式 xxxx-xxxx），使用后立即作废"
              >
                <Input
                  value={recoveryCode}
                  onChange={(e) => setRecoveryCode(e.target.value)}
                  placeholder="xxxx-xxxx"
                  aria-label="恢复码"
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
