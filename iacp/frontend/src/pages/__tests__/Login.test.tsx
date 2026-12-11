import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import { MemoryRouter } from 'react-router-dom';
import Login from '../Login';
import { I18nProvider } from '../../i18n';

const mocks = vi.hoisted(() => ({
  login: vi.fn(),
  register: vi.fn(),
  captcha: vi.fn(),
  recoveryLogin: vi.fn(),
}));

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    authApi: {
      login: mocks.login,
      register: mocks.register,
      captcha: mocks.captcha,
      recoveryLogin: mocks.recoveryLogin,
    },
  };
});

function renderLogin() {
  return render(
    <I18nProvider>
      <AntApp>
        <MemoryRouter initialEntries={['/login']}>
          <Login />
        </MemoryRouter>
      </AntApp>
    </I18nProvider>,
  );
}

async function fillLogin(username = 'admin', password = 'secret123') {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText('用户名'), username);
  await user.type(screen.getByLabelText('密码'), password);
  return user;
}

describe('登录/注册页', () => {
  beforeEach(() => {
    mocks.login.mockReset();
    mocks.register.mockReset();
    mocks.captcha.mockReset();
    mocks.recoveryLogin.mockReset();
  });

  it('默认进入登录模式，展示用户名、密码与登录按钮', () => {
    renderLogin();
    expect(screen.getByText('欢迎归来')).toBeInTheDocument();
    expect(screen.getByLabelText('用户名')).toBeInTheDocument();
    expect(screen.getByLabelText('密码')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /登\s*录/ })).toBeInTheDocument();
    // 登录模式不应出现注册专属字段
    expect(screen.queryByLabelText('昵称')).not.toBeInTheDocument();
  });

  it('切到注册模式后出现昵称与管理员引导令牌字段', async () => {
    const user = userEvent.setup();
    renderLogin();
    await user.click(screen.getByText('注册'));

    expect(screen.getByText('创建账户')).toBeInTheDocument();
    expect(screen.getByLabelText('昵称')).toBeInTheDocument();
    expect(screen.getByLabelText('管理员引导令牌')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '创建并登录' })).toBeInTheDocument();
  });

  it('用户名或密码为空时给出必填校验提示', async () => {
    const user = userEvent.setup();
    renderLogin();
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(await screen.findByText('请输入用户名')).toBeInTheDocument();
    expect(await screen.findByText('请输入密码')).toBeInTheDocument();
  });

  it('密码少于 6 个字符时拒绝提交', async () => {
    const user = userEvent.setup();
    renderLogin();
    await user.type(screen.getByLabelText('用户名'), 'admin');
    await user.type(screen.getByLabelText('密码'), '123');
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(await screen.findByText('至少 6 个字符')).toBeInTheDocument();
  });

  it('用户名少于 3 个字符时拒绝提交', async () => {
    const user = userEvent.setup();
    renderLogin();
    await user.type(screen.getByLabelText('用户名'), 'ab');
    await user.type(screen.getByLabelText('密码'), '123456');
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(await screen.findByText('至少 3 个字符')).toBeInTheDocument();
  });

  it('切换语言后界面文案变为英文并持久化', async () => {
    const user = userEvent.setup();
    renderLogin();
    await user.click(screen.getByRole('button', { name: /切换到英文/ }));

    expect(screen.getByText('Welcome back')).toBeInTheDocument();
    expect(screen.getByLabelText('Username')).toBeInTheDocument();
    expect(localStorage.getItem('iacp_lang')).toBe('en');
  });

  it('登录成功后提示并跳转', async () => {
    mocks.login.mockResolvedValue({ access_token: 't' });
    renderLogin();
    const user = await fillLogin();
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(await screen.findByText('登录成功')).toBeInTheDocument();
    expect(mocks.login).toHaveBeenCalledWith('admin', 'secret123', undefined, undefined);
  });

  it('登录失败时展示后端返回的字符串错误', async () => {
    mocks.login.mockRejectedValue({ response: { data: { detail: '用户名或密码错误' } } });
    renderLogin();
    const user = await fillLogin();
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(await screen.findByText('用户名或密码错误')).toBeInTheDocument();
  });

  it('后端错误码缺少说明时退回默认文案', async () => {
    mocks.login.mockRejectedValue({});
    renderLogin();
    const user = await fillLogin();
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(await screen.findByText('操作失败，请稍后重试')).toBeInTheDocument();
  });

  it('要求验证码时加载题目，未填写答案则拦截提交', async () => {
    mocks.login.mockRejectedValueOnce({
      response: { data: { detail: { code: 'captcha_required' } } },
    });
    mocks.captcha.mockResolvedValue({
      captcha_id: 'c-1',
      image: 'data:image/png;base64,AAAA',
    });
    renderLogin();
    const user = await fillLogin();
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(await screen.findByText('连续登录失败，请输入验证码后重试')).toBeInTheDocument();
    expect(screen.getByAltText('图形验证码')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /登\s*录/ }));
    expect(await screen.findByText('请先填写验证码')).toBeInTheDocument();
    expect(mocks.login).toHaveBeenCalledTimes(1);

    // 换一题会重新拉取验证码
    await user.click(screen.getByRole('button', { name: '换一题' }));
    await waitFor(() => expect(mocks.captcha).toHaveBeenCalledTimes(2));

    mocks.login.mockResolvedValueOnce({});
    await user.type(screen.getByLabelText('验证码答案'), '1234');
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));
    expect(await screen.findByText('登录成功')).toBeInTheDocument();
    expect(mocks.login).toHaveBeenLastCalledWith(
      'admin',
      'secret123',
      { captcha_id: 'c-1', captcha_answer: '1234' },
      undefined,
    );
  });

  it('验证码接口失败时隐藏验证码区块', async () => {
    mocks.login.mockRejectedValueOnce({
      response: { data: { detail: { code: 'captcha_required' } } },
    });
    mocks.captcha.mockRejectedValue(new Error('captcha down'));
    renderLogin();
    const user = await fillLogin();
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(await screen.findByText('连续登录失败，请输入验证码后重试')).toBeInTheDocument();
    expect(screen.queryByAltText('图形验证码')).not.toBeInTheDocument();
  });

  it('要求多因子时切换到动态码输入，未填写则拦截', async () => {
    mocks.login.mockRejectedValueOnce({
      response: { data: { detail: { code: 'mfa_required' } } },
    });
    renderLogin();
    const user = await fillLogin();
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(
      await screen.findByText('该账号已启用多因子认证，请输入验证器动态码'),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /登\s*录/ }));
    expect(await screen.findByText('请输入动态验证码')).toBeInTheDocument();
    expect(mocks.login).toHaveBeenCalledTimes(1);

    // 非数字被过滤，最多保留 6 位
    await user.type(screen.getByLabelText('动态验证码'), '12ab3456789');
    expect(screen.getByLabelText('动态验证码')).toHaveValue('123456');

    mocks.login.mockResolvedValueOnce({});
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));
    expect(await screen.findByText('登录成功')).toBeInTheDocument();
    expect(mocks.login).toHaveBeenLastCalledWith('admin', 'secret123', undefined, '123456');
  });

  it('恢复码登录触发图形验证码时自动切回密码登录', async () => {
    mocks.recoveryLogin.mockRejectedValue({
      response: { data: { detail: { code: 'captcha_required' } } },
    });
    mocks.captcha.mockResolvedValue({
      captcha_id: 'c-2',
      image: 'data:image/png;base64,xx',
      expires_in: 60,
    });
    renderLogin();
    const user = userEvent.setup();

    await user.click(screen.getByText('验证器丢失？使用恢复码'));
    await user.type(screen.getByLabelText('用户名'), 'admin');
    await user.type(screen.getByLabelText('密码'), 'secret123');
    await user.type(screen.getByLabelText('恢复码'), 'abcd-1234');
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(
      await screen.findByText('恢复码登录触发风控，请改用密码 + 图形验证码登录'),
    ).toBeInTheDocument();
    // 已自动退出恢复码模式：验证码可见、恢复码输入框消失
    expect(await screen.findByAltText('图形验证码')).toBeInTheDocument();
    expect(screen.queryByLabelText('恢复码')).toBeNull();
  });

  it('验证器丢失时可用恢复码完成登录', async () => {
    mocks.recoveryLogin.mockResolvedValue({});
    renderLogin();
    const user = userEvent.setup();

    await user.click(screen.getByText('验证器丢失？使用恢复码'));
    await user.type(screen.getByLabelText('用户名'), 'admin');
    await user.type(screen.getByLabelText('密码'), 'secret123');
    await user.type(screen.getByLabelText('恢复码'), 'abcd-1234');
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(await screen.findByText('登录成功')).toBeInTheDocument();
    expect(mocks.recoveryLogin).toHaveBeenCalledWith('admin', 'secret123', 'abcd-1234');
  });

  it('恢复码为空时拦截提交', async () => {
    renderLogin();
    const user = userEvent.setup();

    await user.click(screen.getByText('验证器丢失？使用恢复码'));
    await user.type(screen.getByLabelText('用户名'), 'admin');
    await user.type(screen.getByLabelText('密码'), 'secret123');
    await user.click(screen.getByRole('button', { name: /登\s*录/ }));

    expect(await screen.findByText('请输入恢复码')).toBeInTheDocument();
    expect(mocks.recoveryLogin).not.toHaveBeenCalled();
  });

  it('注册模式提交昵称、邮箱与引导令牌', async () => {
    mocks.register.mockResolvedValue({});
    renderLogin();
    const user = userEvent.setup();
    await user.click(screen.getByText('注册'));
    await user.type(screen.getByLabelText('用户名'), 'newbie');
    await user.type(screen.getByLabelText('昵称'), '新人');
    await user.type(screen.getByLabelText('通知邮箱'), 'newbie@example.com');
    await user.type(screen.getByLabelText('管理员引导令牌'), 'boot-token');
    await user.type(screen.getByLabelText('密码'), 'Abcd1234');
    await user.click(screen.getByRole('button', { name: '创建并登录' }));

    expect(await screen.findByText('注册成功')).toBeInTheDocument();
    expect(mocks.register).toHaveBeenCalledWith(
      'newbie',
      'Abcd1234',
      '新人',
      'boot-token',
      'newbie@example.com',
    );
  });

  it('注册模式拒绝弱密码与非法邮箱', async () => {
    const user = userEvent.setup();
    renderLogin();
    await user.click(screen.getByText('注册'));
    await user.type(screen.getByLabelText('用户名'), 'newbie');
    await user.type(screen.getByLabelText('通知邮箱'), 'not-an-email');
    await user.type(screen.getByLabelText('密码'), 'abcdefgh');
    await user.click(screen.getByRole('button', { name: '创建并登录' }));

    expect(await screen.findByText('邮箱格式不正确')).toBeInTheDocument();
    expect(await screen.findByText('至少 8 位，且同时包含字母和数字')).toBeInTheDocument();
    expect(mocks.register).not.toHaveBeenCalled();
  });
});
