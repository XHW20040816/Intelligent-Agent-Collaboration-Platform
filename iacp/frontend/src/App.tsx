import { useEffect, useState, lazy, Suspense } from 'react';
import { Routes, Route, Navigate, useNavigate, useLocation } from 'react-router-dom';
import {
  Layout,
  Menu,
  Typography,
  Tag,
  App as AntApp,
  Space,
  Button,
  Tooltip,
  Modal,
  Input,
  Spin,
} from 'antd';
import {
  LogoutOutlined,
  UserOutlined,
  GlobalOutlined,
  TeamOutlined,
  SafetyOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  ExperimentOutlined,
  ToolOutlined,
} from '@ant-design/icons';
import {
  Codex,
  Dial,
  Automaton,
  FolderGeometric,
  CodeBrackets,
  EyeOfInsight,
  Sundial,
  Hierarchia,
  TheaterPlay,
  Amphora,
  PapyrusScroll,
  Labyrinth,
  Asclepius,
  Stele,
} from './components/GreekIcons';
import { healthApi, authApi, tokenStore, userApi } from './api';
import ArgoMark from './components/ArgoLogo';
import Dashboard from './pages/Dashboard';
import Agents from './pages/Agents';
import Intents from './pages/Intents';
// 重组件页面懒加载：流程图画布（@xyflow）与 Monaco 编辑器只在进入对应
// 路由时才拉取对应 chunk，首屏不再下载这两块大资源。
const Tasks = lazy(() => import('./pages/Tasks'));
const IdeEditor = lazy(() => import('./pages/IdeEditor'));
import Executions from './pages/Executions';
import Knowledge from './pages/Knowledge';
import Messages from './pages/Messages';
import Examples from './pages/Examples';
import Skills from './pages/Skills';
import IntentManage from './pages/IntentManage';
import Projects from './pages/Projects';
import Health from './pages/Health';
import Ops from './pages/Ops';
import ProTools from './pages/ProTools';
import ApiDocs from './pages/ApiDocs';
import Users from './pages/Users';
import PermissionsPage from './pages/PermissionsPage';
import Login from './pages/Login';
import SecuritySettings from './components/SecuritySettings';
import { useI18n } from './i18n';
import { useTaskNotifications } from './hooks/useTaskNotifications';
import AriaLiveMirror from './components/AriaLiveMirror';
import ErrorBoundary from './components/ErrorBoundary';

const { Sider, Content, Header } = Layout;

/** antd 的 lg 断点是 992px：小于它时侧栏整体收起，不再保留图标轨道。 */
const NARROW_QUERY = '(max-width: 991.98px)';

function useIsNarrow(): boolean {
  const [narrow, setNarrow] = useState<boolean>(
    () => typeof window !== 'undefined' && window.matchMedia(NARROW_QUERY).matches,
  );
  useEffect(() => {
    const mql = window.matchMedia(NARROW_QUERY);
    const onChange = (event: MediaQueryListEvent) => setNarrow(event.matches);
    setNarrow(mql.matches);
    // Safari < 14 只有 addListener，退一步保证旧版内核也能跟随旋转/缩放
    if (mql.addEventListener) mql.addEventListener('change', onChange);
    else mql.addListener(onChange);
    return () => {
      if (mql.removeEventListener) mql.removeEventListener('change', onChange);
      else mql.removeListener(onChange);
    };
  }, []);
  return narrow;
}

/** 懒加载路由的分隔 fallback：antd Spin 居中。 */
function PageFallback() {
  return (
    <div style={{ display: 'flex', justifyContent: 'center', padding: '96px 0' }}>
      <Spin size="large" />
    </div>
  );
}

function MainLayout() {
  const navigate = useNavigate();
  const location = useLocation();
  const { message } = AntApp.useApp();
  const { t, lang, toggle } = useI18n();
  const user0 = tokenStore.getUser();
  const [backendStatus, setBackendStatus] = useState<'online' | 'offline'>('offline');
  const [notifyOpen, setNotifyOpen] = useState(false);
  const [notifyEmail, setNotifyEmail] = useState(user0?.email || '');
  const [savingEmail, setSavingEmail] = useState(false);
  const [securityOpen, setSecurityOpen] = useState(false);
  const user = tokenStore.getUser();
  const isAdmin = user?.role === 'admin';
  const [permissions, setPermissions] = useState<string[]>(user?.permissions || []);

  // 悬浮岛式侧边栏折叠状态（窄屏 breakpoint 自动折叠同样生效），localStorage 持久化
  const [collapsed, setCollapsed] = useState<boolean>(
    () => localStorage.getItem('iacp_sider_collapsed') === '1',
  );
  // 窄屏（< lg）下侧栏收成 0 宽：手机屏只有 390px，留 78px 图标轨道会挤掉
  // 四分之一宽度；antd 在 collapsedWidth=0 时会自动给出悬浮展开把手。
  const isNarrow = useIsNarrow();

  useEffect(() => {
    localStorage.setItem('iacp_sider_collapsed', collapsed ? '1' : '0');
  }, [collapsed]);

  const can = (permission: string) =>
    isAdmin || permissions.includes('*') || permissions.includes(permission);

  useTaskNotifications(!!user);

  const MENU_ITEMS = [
    { key: '/examples', icon: <Codex />, label: t('nav.examples') },
    { key: '/dashboard', icon: <Dial />, label: t('nav.dashboard') },
    // 智能体按用户隔离：每个登录用户都能看到自己的 4 个默认智能体并新增，
    // 因此这一项不再要求 agent:manage（管理员的审批等动作在页面内单独判断）
    { key: '/agents', icon: <Automaton />, label: t('nav.agents') },
    { key: '/projects', icon: <FolderGeometric />, label: t('nav.projects') },
    { key: '/ide', icon: <CodeBrackets />, label: t('nav.ide') },
    { key: '/intents', icon: <EyeOfInsight />, label: t('nav.intents') },
    {
      key: '/intent-manage',
      icon: <Sundial />,
      label: t('nav.intentManage'),
      perm: 'intent:manage',
    },
    { key: '/tasks', icon: <Hierarchia />, label: t('nav.tasks') },
    { key: '/executions', icon: <TheaterPlay />, label: t('nav.executions') },
    { key: '/knowledge', icon: <Amphora />, label: t('nav.knowledge') },
    { key: '/messages', icon: <PapyrusScroll />, label: t('nav.messages'), perm: 'message:read' },
    { key: '/skills', icon: <Labyrinth />, label: t('nav.skills'), perm: 'agent:manage' },
    { key: '/pro', icon: <ExperimentOutlined />, label: t('nav.pro') },
    { key: '/users', icon: <TeamOutlined />, label: t('nav.users'), perm: 'user:manage' },
    {
      key: '/permissions',
      icon: <SafetyOutlined />,
      label: t('nav.permissions'),
      perm: 'config:manage',
    },
    { key: '/ops', icon: <ToolOutlined />, label: t('nav.ops'), perm: 'config:manage' },
    { key: '/system-health', icon: <Asclepius />, label: t('nav.health') },
    { key: '/api-docs', icon: <Stele />, label: t('nav.apiDocs') },
  ];
  // 菜单可见性统一由后端下发的权限矩阵驱动，避免前端硬编码角色
  const menuItems = MENU_ITEMS.filter((i) => !i.perm || can(i.perm));

  useEffect(() => {
    userApi
      .me()
      .then((me) => {
        setPermissions(me.permissions || []);
        const current = tokenStore.getUser();
        if (current) tokenStore.setUser({ ...current, ...me });
      })
      .catch(() => {
        // 401 由拦截器统一处理，其余错误保持登录响应里的权限快照
      });
    healthApi
      .check()
      .then(() => setBackendStatus('online'))
      .catch(() => {
        setBackendStatus('offline');
        message.warning('后端服务未连接，请先启动后端');
      });
    const timer = setInterval(() => {
      healthApi
        .check()
        .then(() => setBackendStatus('online'))
        .catch(() => setBackendStatus('offline'));
    }, 10000);
    return () => clearInterval(timer);
  }, [message]);

  const selectedKey = menuItems.find((i) => i.key === location.pathname)?.key || '/dashboard';

  const handleLogout = async () => {
    try {
      await authApi.logout();
    } catch {
      // 注销接口失败也要清理本地登录态（tokenStore 已在 finally 中清空）
    } finally {
      navigate('/login', { replace: true });
    }
  };

  return (
    <Layout style={{ minHeight: '100vh' }}>
      <a className="skip-link" href="#main-content">
        {t('header.skip')}
      </a>
      <Sider
        width={232}
        collapsedWidth={isNarrow ? 0 : 78}
        breakpoint="lg"
        collapsible
        collapsed={collapsed}
        onCollapse={setCollapsed}
        trigger={null}
        className={`app-sider ${collapsed ? 'is-collapsed' : ''}`}
      >
        <div className="app-logo">
          <div className="app-logo-badge">
            <ArgoMark size={30} />
          </div>
          <div>
            <div className="logo-text">ARGO</div>
            <div className="logo-sub">阿尔戈号 · 多智能体协同</div>
          </div>
          <Tooltip title={collapsed ? '展开侧边栏' : '收起侧边栏'} placement="right">
            <Button
              type="text"
              className="sider-toggle"
              icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
              onClick={() => setCollapsed((v) => !v)}
              aria-label={collapsed ? '展开侧边栏' : '收起侧边栏'}
            />
          </Tooltip>
        </div>
        <Menu
          theme="dark"
          mode="inline"
          inlineCollapsed={collapsed}
          selectedKeys={[selectedKey]}
          items={menuItems}
          onClick={({ key }) => navigate(key)}
          aria-label={t('nav.dashboard')}
        />
        <div className="sider-art" aria-hidden="true" />
        {!collapsed && (
          <div className="sider-footer" aria-hidden="true">
            <div className="sider-footer-rule" />
            <div className="sider-footer-caption">ARGO · IACP</div>
            <div className="sider-footer-sub">意图驱动 · 众智同舟</div>
          </div>
        )}
      </Sider>
      <Layout>
        <Header
          className="app-header"
          style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}
        >
          <div className="app-header-title-group">
            <div className="header-kicker" aria-hidden="true">
              ARGO · IACP · CONSOLE
            </div>
            <Typography.Title level={4} className="app-header-title" style={{ margin: 0 }}>
              {menuItems.find((i) => location.pathname.startsWith(i.key))?.label || 'IACP'}
            </Typography.Title>
            <div className="header-rule" aria-hidden="true" />
          </div>
          <Space size={16}>
            {user?.username && (
              <Button
                type="text"
                className="header-user"
                onClick={() => setNotifyOpen(true)}
                aria-label={`${user.nickname || user.username} · ${t('users.notificationEmail')}`}
                data-i18n-ignore
              >
                <UserOutlined aria-hidden /> {user.nickname || user.username}
              </Button>
            )}
            <Tag
              color={backendStatus === 'online' ? 'success' : 'error'}
              style={{ marginInlineEnd: 0 }}
              role="status"
              aria-live="polite"
            >
              <span className={`status-dot ${backendStatus}`} aria-hidden="true" />
              {backendStatus === 'online' ? t('header.backendOnline') : t('header.backendOffline')}
            </Tag>
            <Tooltip title={t('header.language')}>
              <Button
                data-i18n-ignore
                size="small"
                icon={<GlobalOutlined />}
                onClick={toggle}
                aria-label={lang === 'zh' ? 'EN 切换到英文' : '中 Switch to Chinese'}
              >
                {lang === 'zh' ? 'EN' : '中'}
              </Button>
            </Tooltip>
            <Button size="small" onClick={() => setSecurityOpen(true)}>
              {t('header.security')}
            </Button>
            <Button
              size="small"
              icon={<LogoutOutlined />}
              onClick={handleLogout}
              aria-label={t('header.logout')}
            >
              {t('header.logout')}
            </Button>
          </Space>
        </Header>
        <Content
          className={`app-content page-${location.pathname.split('/')[1] || 'dashboard'}`}
          id="main-content"
          tabIndex={-1}
        >
          <div key={location.pathname} className="page-enter">
            {/* 页面级边界：单页渲染异常只毁这一块，侧边栏与头部仍可用；
                外层 div 带 pathname key，切换路由即整体重建，错误状态自动复位 */}
            <ErrorBoundary>
              <Routes>
                <Route path="/dashboard" element={<Dashboard />} />
                <Route path="/agents" element={<Agents />} />
                <Route path="/intents" element={<Intents />} />
                <Route path="/projects" element={<Projects />} />
                <Route
                  path="/ide"
                  element={
                    <Suspense fallback={<PageFallback />}>
                      <IdeEditor />
                    </Suspense>
                  }
                />
                <Route
                  path="/intent-manage"
                  element={
                    can('intent:manage') ? <IntentManage /> : <Navigate to="/dashboard" replace />
                  }
                />
                <Route path="/examples" element={<Examples />} />
                <Route
                  path="/tasks"
                  element={
                    <Suspense fallback={<PageFallback />}>
                      <Tasks />
                    </Suspense>
                  }
                />
                <Route path="/executions" element={<Executions />} />
                <Route path="/knowledge" element={<Knowledge />} />
                <Route
                  path="/messages"
                  element={
                    can('message:read') ? <Messages /> : <Navigate to="/dashboard" replace />
                  }
                />
                <Route
                  path="/skills"
                  element={can('agent:manage') ? <Skills /> : <Navigate to="/dashboard" replace />}
                />
                <Route path="/pro" element={<ProTools />} />
                <Route
                  path="/users"
                  element={can('user:manage') ? <Users /> : <Navigate to="/dashboard" replace />}
                />
                <Route
                  path="/permissions"
                  element={
                    can('config:manage') ? (
                      <PermissionsPage />
                    ) : (
                      <Navigate to="/dashboard" replace />
                    )
                  }
                />
                <Route path="/system-health" element={<Health />} />
                <Route
                  path="/ops"
                  element={can('config:manage') ? <Ops /> : <Navigate to="/dashboard" replace />}
                />
                <Route path="/api-docs" element={<ApiDocs />} />
                <Route path="*" element={<Navigate to="/dashboard" replace />} />
              </Routes>
            </ErrorBoundary>
          </div>
        </Content>
        <Modal
          title={t('users.notificationEmail')}
          open={notifyOpen}
          okText={t('users.notificationSave')}
          cancelText={t('common.cancel')}
          confirmLoading={savingEmail}
          onCancel={() => setNotifyOpen(false)}
          onOk={async () => {
            setSavingEmail(true);
            try {
              const res = await userApi.setNotificationEmail(notifyEmail);
              const current = tokenStore.getUser();
              if (current) tokenStore.setUser({ ...current, email: res.email });
              message.success(t('users.notificationSaved'));
              setNotifyOpen(false);
            } catch (err) {
              const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data
                ?.detail;
              message.error(detail || t('login.failed'));
            } finally {
              setSavingEmail(false);
            }
          }}
        >
          <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
            {t('users.notificationHint')}
          </Typography.Paragraph>
          <Input
            value={notifyEmail}
            onChange={(e) => setNotifyEmail(e.target.value)}
            placeholder="you@example.com"
            aria-label={t('users.notificationEmail')}
          />
        </Modal>
        <SecuritySettings open={securityOpen} onClose={() => setSecurityOpen(false)} />
        <AriaLiveMirror />
      </Layout>
    </Layout>
  );
}

export default function App() {
  const location = useLocation();

  if (location.pathname === '/login') {
    return (
      <>
        <Routes>
          <Route path="/login" element={<Login />} />
          <Route path="*" element={<Navigate to="/login" replace />} />
        </Routes>
        <AriaLiveMirror />
      </>
    );
  }

  if (!tokenStore.getUser()) {
    // 登录态由 HttpOnly Cookie 承载，前端无法读取 token；
    // 本地用户快照作为路由守卫，真实过期由 401 拦截器兜底回登录页
    return <Navigate to="/login" replace />;
  }

  // 外层边界兜住布局自身的渲染异常（菜单/头部数据异常），
  // 内层页面边界兜住页面异常，二者叠加才不会出现整站白屏
  return (
    <ErrorBoundary>
      <MainLayout />
    </ErrorBoundary>
  );
}
