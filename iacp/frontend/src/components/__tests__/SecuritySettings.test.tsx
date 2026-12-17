import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import SecuritySettings from '../SecuritySettings';

const mfaStatusMock = vi.fn();
const mfaSetupMock = vi.fn();
const mfaEnableMock = vi.fn();
const mfaDisableMock = vi.fn();
const changePasswordMock = vi.fn();
const clearMock = vi.fn();
const recoveryStatusMock = vi.fn();
const recoveryGenerateMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    authApi: {
      ...actual.authApi,
      mfaStatus: (...args: unknown[]) => mfaStatusMock(...args),
      mfaSetup: (...args: unknown[]) => mfaSetupMock(...args),
      mfaEnable: (...args: unknown[]) => mfaEnableMock(...args),
      mfaDisable: (...args: unknown[]) => mfaDisableMock(...args),
      changePassword: (...args: unknown[]) => changePasswordMock(...args),
      recoveryCodesStatus: (...args: unknown[]) => recoveryStatusMock(...args),
      generateRecoveryCodes: (...args: unknown[]) => recoveryGenerateMock(...args),
    },
    tokenStore: {
      ...actual.tokenStore,
      clear: () => clearMock(),
    },
  };
});

function renderSettings(open: boolean, onClose: () => void = () => {}) {
  return render(
    <AntApp>
      <SecuritySettings open={open} onClose={onClose} />
    </AntApp>,
  );
}

async function clickButton(user: ReturnType<typeof userEvent.setup>, name: string) {
  let button: HTMLElement | undefined;
  await waitFor(() => {
    // 加载中的 antd 按钮无障碍名称会带上 loading 前缀，且点击会被忽略
    button = screen.getByRole('button', { name: new RegExp(name) });
    expect(button.className).not.toContain('ant-btn-loading');
  });
  await user.click(button as HTMLElement);
}

async function startSetupFlow(user: ReturnType<typeof userEvent.setup>) {
  mfaSetupMock.mockResolvedValue({
    secret: 'SECRET-123',
    otpauth_uri: 'otpauth://totp/IACP?secret=SECRET-123',
    digits: 6,
    period: 30,
  });
  renderSettings(true);
  await clickButton(user, '生成密钥');
  await screen.findByText('SECRET-123');
}

describe('SecuritySettings', () => {
  beforeEach(() => {
    [mfaStatusMock, mfaSetupMock, mfaEnableMock, mfaDisableMock, changePasswordMock].forEach((m) =>
      m.mockReset(),
    );
    recoveryStatusMock.mockReset();
    recoveryGenerateMock.mockReset();
    clearMock.mockReset();
    mfaStatusMock.mockResolvedValue({ enabled: false });
    recoveryStatusMock.mockResolvedValue({ remaining: 8 });
  });

  it('关闭时不请求状态，打开后读取状态并显示未启用', async () => {
    const onClose = vi.fn();
    const { rerender } = renderSettings(false, onClose);
    expect(mfaStatusMock).not.toHaveBeenCalled();
    expect(screen.queryByText(/账户安全/)).not.toBeInTheDocument();

    rerender(
      <AntApp>
        <SecuritySettings open onClose={onClose} />
      </AntApp>,
    );

    expect(await screen.findByText(/当前状态/)).toBeInTheDocument();
    expect(await screen.findByText('未启用')).toBeInTheDocument();
    expect(mfaStatusMock).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/使用 Google Authenticator/)).toBeInTheDocument();
  });

  it('读取两步验证状态失败时提示错误', async () => {
    mfaStatusMock.mockRejectedValue(new Error('backend down'));
    renderSettings(true);

    expect(await screen.findByText('读取两步验证状态失败')).toBeInTheDocument();
  });

  it('生成密钥后展示密钥、otpauth 地址与动态码输入框', async () => {
    const user = userEvent.setup();
    await startSetupFlow(user);

    expect(screen.getByText(/每 30 秒生成 6 位动态码/)).toBeInTheDocument();
    expect(screen.getByText('otpauth://totp/IACP?secret=SECRET-123')).toBeInTheDocument();
    expect(screen.getByLabelText('启用动态码')).toBeInTheDocument();
    expect(mfaSetupMock).toHaveBeenCalledTimes(1);
  });

  it('生成密钥失败时优先展示接口 detail，缺省时使用兜底文案', async () => {
    const user = userEvent.setup();
    mfaSetupMock
      .mockRejectedValueOnce({ response: { data: { detail: '密钥服务不可用' } } })
      .mockRejectedValueOnce(new Error('boom'));
    renderSettings(true);

    await clickButton(user, '生成密钥');
    expect(await screen.findByText('密钥服务不可用')).toBeInTheDocument();

    await clickButton(user, '生成密钥');
    expect(await screen.findByText('生成密钥失败')).toBeInTheDocument();
  });

  it('动态码输入只保留数字并截断到 6 位，长度不足时拒绝启用', async () => {
    const user = userEvent.setup();
    await startSetupFlow(user);

    const input = screen.getByLabelText('启用动态码') as HTMLInputElement;
    await user.type(input, '1a2b3c4d5e6f7g');
    expect(input.value).toBe('123456');

    await user.clear(input);
    await user.type(screen.getByLabelText('启用动态码'), '123');
    await clickButton(user, '验证并启用');

    expect(await screen.findByText('请输入 6 位动态码')).toBeInTheDocument();
    expect(mfaEnableMock).not.toHaveBeenCalled();
  });

  it('输入 6 位动态码启用成功：提示并重新读取状态、清空 setup', async () => {
    const user = userEvent.setup();
    await startSetupFlow(user);
    mfaEnableMock.mockResolvedValue({ enabled: true });

    await user.type(screen.getByLabelText('启用动态码'), '123456');
    await clickButton(user, '验证并启用');

    expect(await screen.findByText('两步验证已启用，下次登录需要动态码')).toBeInTheDocument();
    expect(mfaEnableMock).toHaveBeenCalledWith('123456');
    await waitFor(() => expect(mfaStatusMock).toHaveBeenCalledTimes(2));
    expect(screen.queryByLabelText('启用动态码')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /生成密钥/ })).toBeInTheDocument();
  });

  it('启用失败时展示 detail 或兜底文案', async () => {
    const user = userEvent.setup();
    await startSetupFlow(user);
    mfaEnableMock
      .mockRejectedValueOnce({ response: { data: { detail: '动态码无效' } } })
      .mockRejectedValueOnce(new Error('boom'));

    await user.type(screen.getByLabelText('启用动态码'), '111111');
    await clickButton(user, '验证并启用');
    expect(await screen.findByText('动态码无效')).toBeInTheDocument();

    await clickButton(user, '验证并启用');
    expect(await screen.findByText('操作失败')).toBeInTheDocument();
  });

  it('已启用时展示关闭入口，动态码校验失败不调用接口', async () => {
    const user = userEvent.setup();
    mfaStatusMock.mockResolvedValue({ enabled: true });
    renderSettings(true);

    expect(await screen.findByText('已启用')).toBeInTheDocument();
    const input = screen.getByLabelText('关闭动态码');
    await user.type(input, '12');
    await clickButton(user, '关闭两步验证');

    expect(await screen.findByText('请输入 6 位动态码')).toBeInTheDocument();
    expect(mfaDisableMock).not.toHaveBeenCalled();
  });

  it('关闭两步验证成功与失败（detail / 兜底）', async () => {
    const user = userEvent.setup();
    mfaStatusMock.mockResolvedValue({ enabled: true });
    mfaDisableMock
      .mockResolvedValueOnce({})
      .mockRejectedValueOnce({ response: { data: { detail: '动态码错误' } } })
      .mockRejectedValueOnce(new Error('boom'));
    renderSettings(true);

    await screen.findByText('已启用');
    const input = screen.getByLabelText('关闭动态码');
    await user.type(input, '654321');
    await clickButton(user, '关闭两步验证');
    expect(await screen.findByText('两步验证已关闭')).toBeInTheDocument();
    expect(mfaDisableMock).toHaveBeenCalledWith('654321');
    await waitFor(() => expect(mfaStatusMock).toHaveBeenCalledTimes(2));

    await user.type(screen.getByLabelText('关闭动态码'), '654321');
    await clickButton(user, '关闭两步验证');
    expect(await screen.findByText('动态码错误')).toBeInTheDocument();

    await clickButton(user, '关闭两步验证');
    expect(await screen.findByText('操作失败')).toBeInTheDocument();
  });

  it('修改密码按钮在字段未填满时禁用', async () => {
    mfaStatusMock.mockResolvedValue({ enabled: false });
    renderSettings(true);
    await screen.findByText('未启用');

    const submit = screen.getByRole('button', { name: '修改密码' });
    expect(submit).toBeDisabled();
  });

  it('两次新密码不一致时提示且不调用接口', async () => {
    const user = userEvent.setup();
    renderSettings(true);
    await screen.findByText('未启用');

    await user.type(screen.getByLabelText('当前密码'), 'old-pass1');
    await user.type(screen.getByLabelText('新密码'), 'abcd1234');
    await user.type(screen.getByLabelText('确认新密码'), 'abcd12345');
    await clickButton(user, '修改密码');

    expect(await screen.findByText('两次输入的新密码不一致')).toBeInTheDocument();
    expect(changePasswordMock).not.toHaveBeenCalled();
  });

  it('新密码不满足长度/字母/数字规则时拒绝提交', async () => {
    const user = userEvent.setup();
    renderSettings(true);
    await screen.findByText('未启用');

    const newPwd = screen.getByLabelText('新密码');
    const confirmPwd = screen.getByLabelText('确认新密码');
    await user.type(screen.getByLabelText('当前密码'), 'old-pass1');

    for (const candidate of ['abc1', 'abcdefgh', '12345678']) {
      await user.clear(newPwd);
      await user.type(newPwd, candidate);
      await user.clear(confirmPwd);
      await user.type(confirmPwd, candidate);
      await clickButton(user, '修改密码');
      await waitFor(() =>
        expect(screen.getAllByText('新密码至少 8 位，且需包含字母和数字').length).toBeGreaterThan(
          0,
        ),
      );
    }

    expect(screen.getAllByText('新密码至少 8 位，且需包含字母和数字')).toHaveLength(3);
    expect(changePasswordMock).not.toHaveBeenCalled();
  });

  it('修改密码成功：调用接口、清理本地登录态并关闭弹窗', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    changePasswordMock.mockResolvedValue({});
    renderSettings(true, onClose);
    await screen.findByText('未启用');

    await user.type(screen.getByLabelText('当前密码'), 'old-pass1');
    await user.type(screen.getByLabelText('新密码'), 'abcd1234');
    await user.type(screen.getByLabelText('确认新密码'), 'abcd1234');
    await clickButton(user, '修改密码');

    expect(await screen.findByText('密码已修改，请重新登录')).toBeInTheDocument();
    expect(changePasswordMock).toHaveBeenCalledWith('old-pass1', 'abcd1234');
    expect(clearMock).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('修改密码失败时展示 detail 或兜底文案', async () => {
    const user = userEvent.setup();
    changePasswordMock
      .mockRejectedValueOnce({ response: { data: { detail: '旧密码错误' } } })
      .mockRejectedValueOnce(new Error('boom'));
    renderSettings(true);
    await screen.findByText('未启用');

    await user.type(screen.getByLabelText('当前密码'), 'old-pass1');
    await user.type(screen.getByLabelText('新密码'), 'abcd1234');
    await user.type(screen.getByLabelText('确认新密码'), 'abcd1234');

    await clickButton(user, '修改密码');
    expect(await screen.findByText('旧密码错误')).toBeInTheDocument();

    await clickButton(user, '修改密码');
    expect(await screen.findByText('修改密码失败')).toBeInTheDocument();
  });

  it('生成恢复码后展示一次性明文与剩余数量', async () => {
    const user = userEvent.setup();
    mfaStatusMock.mockResolvedValue({ enabled: true });
    recoveryGenerateMock.mockResolvedValue({
      codes: ['aaaa-bbbb', 'cccc-dddd'],
      count: 2,
    });
    renderSettings(true);
    await screen.findByText('已启用');
    expect(screen.getByText('8 个')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /生成 \/ 重置恢复码/ }));
    const confirmDialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.click(within(confirmDialog).getByRole('button', { name: /生\s*成/ }));

    expect(await screen.findByText('aaaa-bbbb')).toBeInTheDocument();
    expect(screen.getByText('cccc-dddd')).toBeInTheDocument();
    expect(screen.getByText('2 个')).toBeInTheDocument();
    expect(recoveryGenerateMock).toHaveBeenCalledTimes(1);
  });

  it('未启用两步验证时不展示恢复码生成入口', async () => {
    renderSettings(true);
    await screen.findByText('未启用');

    expect(screen.getByText('先启用两步验证，再生成恢复码')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /生成 \/ 重置恢复码/ })).not.toBeInTheDocument();
  });

  it('恢复码余量读取失败时显示未知而不是报错', async () => {
    mfaStatusMock.mockResolvedValue({ enabled: true });
    recoveryStatusMock.mockRejectedValue(new Error('recovery down'));
    renderSettings(true);

    await screen.findByText('已启用');
    expect(await screen.findByText('未知')).toBeInTheDocument();
    // 余量未知不影响生成入口
    expect(screen.getByRole('button', { name: /生成 \/ 重置恢复码/ })).toBeInTheDocument();
  });

  it('生成恢复码失败时展示 detail，缺省时使用兜底文案', async () => {
    const user = userEvent.setup();
    mfaStatusMock.mockResolvedValue({ enabled: true });
    recoveryGenerateMock
      .mockRejectedValueOnce({ response: { data: { detail: '恢复码服务不可用' } } })
      .mockRejectedValueOnce(new Error('boom'));
    renderSettings(true);
    await screen.findByText('已启用');

    await user.click(screen.getByRole('button', { name: /生成 \/ 重置恢复码/ }));
    let dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.click(within(dialog).getByRole('button', { name: /生\s*成/ }));
    expect(await screen.findByText('恢复码服务不可用')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /生成 \/ 重置恢复码/ }));
    dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.click(within(dialog).getByRole('button', { name: /生\s*成/ }));
    expect(await screen.findByText('生成恢复码失败')).toBeInTheDocument();
  });

  it('恢复码余量为 0 时提示已用尽，生成后可就地隐藏明文', async () => {
    const user = userEvent.setup();
    mfaStatusMock.mockResolvedValue({ enabled: true });
    recoveryStatusMock.mockResolvedValue({ remaining: 0 });
    // 后端未返回 count 时按明细长度兜底
    recoveryGenerateMock.mockResolvedValue({ codes: ['only-one-code'] });
    renderSettings(true);

    await screen.findByText('已启用');
    expect(await screen.findByText('0 个')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /生成 \/ 重置恢复码/ }));
    const dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.click(within(dialog).getByRole('button', { name: /生\s*成/ }));

    expect(await screen.findByText('only-one-code')).toBeInTheDocument();
    expect(screen.getByText('1 个')).toBeInTheDocument();
    expect(await screen.findByText('已生成 1 个恢复码')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '我已保存，隐藏' }));
    expect(screen.queryByText('only-one-code')).not.toBeInTheDocument();
  });

  it('点击关闭按钮触发 onClose', async () => {
    const onClose = vi.fn();
    renderSettings(true, onClose);
    await screen.findByText('未启用');

    const closeButton = document.querySelector('.ant-modal-close');
    expect(closeButton).not.toBeNull();
    fireEvent.click(closeButton as Element);

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  });
});
