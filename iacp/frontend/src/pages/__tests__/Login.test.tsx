import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import { MemoryRouter } from 'react-router-dom';
import Login from '../Login';
import { I18nProvider } from '../../i18n';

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

describe('登录/注册页', () => {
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
});
