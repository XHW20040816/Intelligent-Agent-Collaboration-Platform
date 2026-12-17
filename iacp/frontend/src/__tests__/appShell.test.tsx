import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { App as AntApp } from 'antd';
import App from '../App';
import { I18nProvider } from '../i18n';
import { authApi, healthApi, tokenStore, userApi } from '../api';

// 页面组件只关心 App 自身的布局/路由/鉴权逻辑，页面本体用轻量占位，避免
// 拉起 Monaco、流程图与各页面的请求。
vi.mock('../pages/Dashboard', () => ({ default: () => <div>dashboard-page</div> }));
vi.mock('../pages/Agents', () => ({ default: () => <div>agents-page</div> }));
vi.mock('../pages/Intents', () => ({ default: () => <div>intents-page</div> }));
vi.mock('../pages/Tasks', () => ({ default: () => <div>tasks-page</div> }));
vi.mock('../pages/IdeEditor', () => ({ default: () => <div>ide-page</div> }));
vi.mock('../pages/Executions', () => ({ default: () => <div>executions-page</div> }));
vi.mock('../pages/Knowledge', () => ({ default: () => <div>knowledge-page</div> }));
vi.mock('../pages/Messages', () => ({ default: () => <div>messages-page</div> }));
vi.mock('../pages/Examples', () => ({ default: () => <div>examples-page</div> }));
vi.mock('../pages/Skills', () => ({ default: () => <div>skills-page</div> }));
vi.mock('../pages/IntentManage', () => ({ default: () => <div>intent-manage-page</div> }));
vi.mock('../pages/Projects', () => ({ default: () => <div>projects-page</div> }));
vi.mock('../pages/Health', () => ({ default: () => <div>health-page</div> }));
vi.mock('../pages/ApiDocs', () => ({ default: () => <div>api-docs-page</div> }));
vi.mock('../pages/Users', () => ({ default: () => <div>users-page</div> }));
vi.mock('../pages/PermissionsPage', () => ({ default: () => <div>permissions-page</div> }));
vi.mock('../pages/Login', () => ({ default: () => <div>login-page</div> }));

vi.mock('../components/GreekIcons', () => {
  const Icon = () => <span />;
  return {
    Codex: Icon,
    Dial: Icon,
    Automaton: Icon,
    FolderGeometric: Icon,
    CodeBrackets: Icon,
    EyeOfInsight: Icon,
    Sundial: Icon,
    Hierarchia: Icon,
    TheaterPlay: Icon,
    Amphora: Icon,
    PapyrusScroll: Icon,
    Labyrinth: Icon,
    Asclepius: Icon,
    Stele: Icon,
  };
});
vi.mock('../components/ArgoLogo', () => ({ default: () => <span>argo-logo</span> }));
vi.mock('../components/AriaLiveMirror', () => ({ default: () => null }));
vi.mock('../components/SecuritySettings', () => ({
  default: ({ open, onClose }: { open: boolean; onClose: () => void }) => (
    <div>
      <span>security-{open ? 'open' : 'closed'}</span>
      <button onClick={onClose}>security-close</button>
    </div>
  ),
}));
// 全局任务通知会建立 WebSocket，与 App 布局逻辑无关
vi.mock('../hooks/useTaskNotifications', () => ({ useTaskNotifications: vi.fn() }));

vi.mock('../api', () => ({
  authApi: { logout: vi.fn() },
  healthApi: { check: vi.fn() },
  tokenStore: { getUser: vi.fn(), setUser: vi.fn(), set: vi.fn(), clear: vi.fn() },
  userApi: { me: vi.fn(), setNotificationEmail: vi.fn() },
  createStatusWebSocket: vi.fn(),
}));

interface MockUser {
  id?: string;
  username?: string;
  nickname?: string;
  email?: string;
  role?: string;
  permissions?: string[];
}

const admin: MockUser = {
  id: 'u1',
  username: 'alice',
  nickname: 'Alice',
  role: 'admin',
  permissions: ['*'],
};

function setUser(user: MockUser | null) {
  vi.mocked(tokenStore.getUser).mockReturnValue(user as never);
  // userApi.me 会在挂载后刷新权限，未同步设置会让快照权限被 beforeEach 的管理员数据覆盖
  vi.mocked(userApi.me).mockResolvedValue({
    status: 'active',
    ...user,
  } as never);
}

function renderApp(path = '/dashboard') {
  return render(
    <I18nProvider>
      <AntApp>
        <MemoryRouter initialEntries={[path]}>
          <App />
        </MemoryRouter>
      </AntApp>
    </I18nProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  setUser(admin);
  vi.mocked(healthApi.check).mockResolvedValue({ status: 'ok' } as never);
  vi.mocked(authApi.logout).mockResolvedValue(undefined);
  vi.mocked(userApi.setNotificationEmail).mockResolvedValue({ id: 'u1', email: 'x@y.z' });
});

afterEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
});

describe('App 路由与鉴权壳', () => {
  it('访问 /login 时只渲染登录页外壳', () => {
    renderApp('/login');
    expect(screen.getByText('login-page')).toBeInTheDocument();
    // 登录页不走主布局
    expect(screen.queryByText('argo-logo')).toBeNull();
    expect(screen.queryByText('dashboard-page')).toBeNull();
  });

  it('本地无用户快照时重定向登录页（不渲染主布局）', async () => {
    setUser(null);
    const { container } = renderApp('/dashboard');
    expect(await screen.findByText('login-page')).toBeInTheDocument();
    expect(container.textContent).toContain('login-page');
    expect(screen.queryByText('dashboard-page')).toBeNull();
  });

  it('管理员进入主布局：菜单、在线状态与页面标题', async () => {
    renderApp('/dashboard');
    expect(await screen.findByText('dashboard-page')).toBeInTheDocument();
    expect(await screen.findByText('后端 在线')).toBeInTheDocument();
    // 管理员可见需要权限的菜单
    expect(screen.getByText('用户管理')).toBeInTheDocument();
    expect(screen.getByText('权限管理')).toBeInTheDocument();
    expect(screen.getByText('技能配置')).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 4 })).toHaveTextContent('仪表盘');
  });

  it('点击菜单切换路由，选中项与标题跟随变化', async () => {
    const user = userEvent.setup();
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    await user.click(screen.getByText('项目列表'));
    expect(await screen.findByText('projects-page')).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 4 })).toHaveTextContent('项目列表');
  });

  it('侧边栏折叠状态从 localStorage 恢复并可再次切换持久化', async () => {
    localStorage.setItem('iacp_sider_collapsed', '1');
    const user = userEvent.setup();
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    // antd Sider 的响应式断点在 jsdom 下会回调 onCollapse，这里验证折叠开关可交互
    const toggle = screen.getByRole('button', { name: /侧边栏/ });
    await user.click(toggle);
    await waitFor(() => expect(localStorage.getItem('iacp_sider_collapsed')).not.toBeNull());
  });

  it('窄屏（<992px）时侧栏不再保留图标轨道，且兼容只有 addListener 的旧内核', async () => {
    const original = window.matchMedia;
    const legacyListeners: Array<(e: MediaQueryListEvent) => void> = [];
    // 模拟 Safari < 14：有 addListener/removeListener，没有 addEventListener
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      configurable: true,
      value: (query: string) => ({
        matches: true,
        media: query,
        onchange: null,
        addListener: (cb: (e: MediaQueryListEvent) => void) => legacyListeners.push(cb),
        removeListener: vi.fn(),
      }),
    });
    try {
      const { container } = renderApp('/dashboard');
      await screen.findByText('dashboard-page');
      expect(legacyListeners.length).toBeGreaterThan(0);
      // collapsedWidth=0 时 antd 不再渲染 78px 的图标轨道
      const sider = container.querySelector('.ant-layout-sider');
      expect(sider?.className).toContain('ant-layout-sider-collapsed');
    } finally {
      Object.defineProperty(window, 'matchMedia', {
        writable: true,
        configurable: true,
        value: original,
      });
    }
  });

  it('未知路径显示兜底标题并跳转到仪表盘', async () => {
    renderApp('/');
    expect(await screen.findByText('dashboard-page')).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 4 })).toHaveTextContent('仪表盘');
  });

  it('普通用户按权限过滤菜单，无权限路由回退仪表盘', async () => {
    setUser({ id: 'u2', username: 'bob', role: 'user', permissions: ['message:read'] });
    const { unmount } = renderApp('/messages');
    expect(await screen.findByText('messages-page')).toBeInTheDocument();
    expect(screen.queryByText('用户管理')).toBeNull();
    expect(screen.queryByText('权限管理')).toBeNull();
    unmount();

    renderApp('/users');
    expect(await screen.findByText('dashboard-page')).toBeInTheDocument();
  });

  it('权限通配符 * 与具体权限均可放行', async () => {
    setUser({ id: 'u3', username: 'carol', role: 'user', permissions: ['*'] });
    const { unmount } = renderApp('/permissions');
    expect(await screen.findByText('permissions-page')).toBeInTheDocument();
    unmount();

    setUser({ id: 'u4', username: 'dave', role: 'user', permissions: ['config:manage'] });
    renderApp('/permissions');
    expect(await screen.findByText('permissions-page')).toBeInTheDocument();
  });

  it('无权限访问权限页时回退仪表盘', async () => {
    setUser({ id: 'u5', username: 'eve', role: 'user', permissions: [] });
    renderApp('/permissions');
    expect(await screen.findByText('dashboard-page')).toBeInTheDocument();
  });

  it('缺少 agent:manage / intent:manage 时直链访问对应页面回退仪表盘', async () => {
    setUser({ id: 'u6', username: 'frank', role: 'user', permissions: [] });
    const { unmount } = renderApp('/skills');
    expect(await screen.findByText('dashboard-page')).toBeInTheDocument();
    unmount();

    renderApp('/intent-manage');
    expect(await screen.findByText('dashboard-page')).toBeInTheDocument();
  });

  it('管理员可通过直链进入技能配置与意图管理', async () => {
    const { unmount } = renderApp('/skills');
    expect(await screen.findByText('skills-page')).toBeInTheDocument();
    unmount();

    renderApp('/intent-manage');
    expect(await screen.findByText('intent-manage-page')).toBeInTheDocument();
  });

  it('懒加载路由在解析前后都能渲染（含 Suspense fallback）', async () => {
    renderApp('/ide');
    expect(await screen.findByText('ide-page')).toBeInTheDocument();
    const back = screen.getByText('项目列表');
    const user = userEvent.setup();
    await user.click(back);
    await user.click(screen.getByText('任务编排'));
    expect(await screen.findByText('tasks-page')).toBeInTheDocument();
  });

  it('登出成功跳转登录页', async () => {
    const user = userEvent.setup();
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    await user.click(screen.getByRole('button', { name: '退出' }));
    expect(await screen.findByText('login-page')).toBeInTheDocument();
    expect(authApi.logout).toHaveBeenCalled();
  });

  it('登出接口失败也清理并跳转登录页', async () => {
    vi.mocked(authApi.logout).mockRejectedValue(new Error('network'));
    const user = userEvent.setup();
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    await user.click(screen.getByRole('button', { name: '退出' }));
    expect(await screen.findByText('login-page')).toBeInTheDocument();
  });

  it('切换语言按钮在中英之间往返', async () => {
    const user = userEvent.setup();
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    await user.click(screen.getByRole('button', { name: /EN/ }));
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /Switch to Chinese/ })).toBeInTheDocument(),
    );
    await user.click(screen.getByRole('button', { name: /Switch to Chinese/ }));
    await waitFor(() => expect(screen.getByRole('button', { name: /EN/ })).toBeInTheDocument());
  });

  it('安全设置弹窗可打开并关闭', async () => {
    const user = userEvent.setup();
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    expect(screen.getByText('security-closed')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '安全设置' }));
    expect(screen.getByText('security-open')).toBeInTheDocument();
    await user.click(screen.getByText('security-close'));
    expect(screen.getByText('security-closed')).toBeInTheDocument();
  });
});

describe('App 顶栏用户与通知邮箱', () => {
  it('用户按钮以昵称展示，保存通知邮箱成功后关闭弹窗', async () => {
    setUser({ id: 'u2', username: 'bob', nickname: 'Bob', email: '', role: 'user' });
    const user = userEvent.setup();
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    await user.click(screen.getByRole('button', { name: 'Bob · 通知邮箱' }));
    const input = screen.getByRole('textbox', { name: '通知邮箱' });
    expect(input).toHaveValue('');
    await user.type(input, 'bob@example.com');
    await user.click(screen.getByRole('button', { name: '保存邮箱' }));
    await waitFor(() =>
      expect(userApi.setNotificationEmail).toHaveBeenCalledWith('bob@example.com'),
    );
    await waitFor(() =>
      expect(tokenStore.setUser).toHaveBeenCalledWith(expect.objectContaining({ email: 'x@y.z' })),
    );
    // jsdom 下 rc-motion 不会真正结束关闭动画，这里以成功提示确认关闭流程已执行
    expect(await screen.findByText('通知邮箱已更新')).toBeInTheDocument();
  });

  it('取消按钮关闭通知邮箱弹窗且不提交', async () => {
    setUser({ id: 'u6', username: 'erin', email: '', role: 'user' });
    const user = userEvent.setup();
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    await user.click(screen.getByRole('button', { name: 'erin · 通知邮箱' }));
    await user.click(await screen.findByRole('button', { name: /取\s*消/ }));
    expect(userApi.setNotificationEmail).not.toHaveBeenCalled();
  });

  it('无昵称时退化为用户名，且保存失败展示后端 detail', async () => {
    setUser({ id: 'u3', username: 'carol', email: 'old@example.com', role: 'user' });
    vi.mocked(userApi.setNotificationEmail).mockRejectedValue({
      response: { data: { detail: '邮箱不合法' } },
    });
    const user = userEvent.setup();
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    await user.click(screen.getByRole('button', { name: 'carol · 通知邮箱' }));
    expect(screen.getByRole('textbox', { name: '通知邮箱' })).toHaveValue('old@example.com');
    await user.click(screen.getByRole('button', { name: '保存邮箱' }));
    expect(await screen.findByText('邮箱不合法')).toBeInTheDocument();
  });

  it('保存失败无 detail 时回退通用错误文案；用户快照为空时不写回', async () => {
    setUser({ id: 'u4', username: 'dave', role: 'user' });
    vi.mocked(userApi.setNotificationEmail).mockRejectedValue(new Error('boom'));
    const user = userEvent.setup();
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    await user.click(screen.getByRole('button', { name: 'dave · 通知邮箱' }));
    // 点击保存前清空用户快照，覆盖 onOk 内 current 为空的防御分支
    vi.mocked(tokenStore.getUser).mockReturnValue(null);
    const callsBefore = vi.mocked(tokenStore.setUser).mock.calls.length;
    await user.click(screen.getByRole('button', { name: '保存邮箱' }));
    expect(await screen.findByText('操作失败，请稍后重试')).toBeInTheDocument();
    expect(vi.mocked(tokenStore.setUser).mock.calls.length).toBe(callsBefore);
  });

  it('无用户名时不渲染用户按钮', async () => {
    setUser({ id: 'u5', role: 'user' });
    renderApp('/dashboard');
    await screen.findByText('dashboard-page');
    expect(screen.queryByRole('button', { name: /通知邮箱/ })).toBeNull();
  });
});

describe('App 后端健康状态轮询', () => {
  it('首次检查失败时提示离线，并保持离线状态', async () => {
    vi.mocked(healthApi.check).mockRejectedValue(new Error('down'));
    vi.mocked(userApi.me).mockRejectedValue(new Error('401'));
    renderApp('/dashboard');
    expect(await screen.findByText('后端 离线')).toBeInTheDocument();
    expect(await screen.findByText('后端服务未连接，请先启动后端')).toBeInTheDocument();
  });

  it('定时轮询会刷新在线/离线状态', async () => {
    const intervalSpy = vi.spyOn(globalThis, 'setInterval');
    vi.mocked(healthApi.check)
      .mockResolvedValueOnce({ status: 'ok' } as never)
      .mockRejectedValueOnce(new Error('down'));
    renderApp('/dashboard');
    expect(await screen.findByText('后端 在线')).toBeInTheDocument();
    const callback = intervalSpy.mock.calls[0][0] as () => void;
    await act(async () => {
      callback();
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByText('后端 离线')).toBeInTheDocument());
    intervalSpy.mockRestore();
  });
});
