import { useEffect, useState } from 'react';
import { Routes, Route, Navigate, useNavigate, useLocation } from 'react-router-dom';
import { Layout, Menu, Typography, Tag, App as AntApp, Space, Button } from 'antd';
import { LogoutOutlined, UserOutlined } from '@ant-design/icons';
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
import { healthApi, authApi, tokenStore } from './api';
import ArgoMark from './components/ArgoLogo';
import Dashboard from './pages/Dashboard';
import Agents from './pages/Agents';
import Intents from './pages/Intents';
import Tasks from './pages/Tasks';
import Executions from './pages/Executions';
import Knowledge from './pages/Knowledge';
import Messages from './pages/Messages';
import Examples from './pages/Examples';
import Skills from './pages/Skills';
import IntentManage from './pages/IntentManage';
import Projects from './pages/Projects';
import IdeEditor from './pages/IdeEditor';
import Health from './pages/Health';
import ApiDocs from './pages/ApiDocs';
import Login from './pages/Login';

const { Sider, Content, Header } = Layout;

const MENU_ITEMS = [
  { key: '/examples', icon: <Codex />, label: '意图示例' },
  { key: '/dashboard', icon: <Dial />, label: '仪表盘' },
  { key: '/agents', icon: <Automaton />, label: '智能体管理' },
  { key: '/projects', icon: <FolderGeometric />, label: '项目列表' },
  { key: '/ide', icon: <CodeBrackets />, label: '项目IDE' },
  { key: '/intents', icon: <EyeOfInsight />, label: '意图提交' },
  { key: '/intent-manage', icon: <Sundial />, label: '意图管理' },
  { key: '/tasks', icon: <Hierarchia />, label: '任务编排' },
  { key: '/executions', icon: <TheaterPlay />, label: '执行监控' },
  { key: '/knowledge', icon: <Amphora />, label: '知识库' },
  { key: '/messages', icon: <PapyrusScroll />, label: '消息日志' },
  { key: '/skills', icon: <Labyrinth />, label: '技能配置' },
  { key: '/health', icon: <Asclepius />, label: '健康检查' },
  { key: '/docs', icon: <Stele />, label: 'API 文档' },
];

function MainLayout() {
  const navigate = useNavigate();
  const location = useLocation();
  const { message } = AntApp.useApp();
  const [backendStatus, setBackendStatus] = useState<'online' | 'offline'>('offline');
  const user = tokenStore.getUser();
  const isAdmin = user?.role === 'admin';
  // 消息日志仅管理员可读（后端 /messages 为管理员专属）
  const menuItems = MENU_ITEMS.filter((i) => isAdmin || i.key !== '/messages');

  useEffect(() => {
    healthApi.check()
      .then(() => setBackendStatus('online'))
      .catch(() => {
        setBackendStatus('offline');
        message.warning('后端服务未连接，请先启动后端');
      });
    const timer = setInterval(() => {
      healthApi.check()
        .then(() => setBackendStatus('online'))
        .catch(() => setBackendStatus('offline'));
    }, 10000);
    return () => clearInterval(timer);
  }, []);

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
      <Sider width={232} className="app-sider">
        <div className="app-logo">
          <div className="app-logo-badge">
            <ArgoMark size={30} />
          </div>
          <div>
            <div className="logo-text">ARGO</div>
            <div className="logo-sub">阿尔戈号 · 多智能体协同</div>
          </div>
        </div>
        <Menu
          theme="dark"
          mode="inline"
          selectedKeys={[selectedKey]}
          items={menuItems}
          onClick={({ key }) => navigate(key)}
        />
        <div className="sider-art" />
      </Sider>
      <Layout>
        <Header
          className="app-header"
          style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}
        >
          <div className="app-header-title-group">
            <Typography.Title level={4} className="app-header-title" style={{ margin: 0 }}>
              {menuItems.find((i) => location.pathname.startsWith(i.key))?.label || 'IACP'}
            </Typography.Title>
            <div className="header-rule" />
          </div>
          <Space size={16}>
            {user?.username && (
              <span className="header-user">
                <UserOutlined /> {user.nickname || user.username}
              </span>
            )}
            <Tag color={backendStatus === 'online' ? 'success' : 'error'} style={{ marginInlineEnd: 0 }}>
              <span className={`status-dot ${backendStatus}`} />
              后端 {backendStatus === 'online' ? '在线' : '离线'}
            </Tag>
            <Button size="small" icon={<LogoutOutlined />} onClick={handleLogout}>
              退出
            </Button>
          </Space>
        </Header>
        <Content className="app-content">
          <Routes>
            <Route path="/dashboard" element={<Dashboard />} />
            <Route path="/agents" element={<Agents />} />
            <Route path="/intents" element={<Intents />} />
            <Route path="/projects" element={<Projects />} />
            <Route path="/ide" element={<IdeEditor />} />
            <Route path="/intent-manage" element={<IntentManage />} />
            <Route path="/examples" element={<Examples />} />
            <Route path="/tasks" element={<Tasks />} />
            <Route path="/executions" element={<Executions />} />
            <Route path="/knowledge" element={<Knowledge />} />
            <Route path="/messages" element={isAdmin ? <Messages /> : <Navigate to="/dashboard" replace />} />
            <Route path="/skills" element={<Skills />} />
            <Route path="/health" element={<Health />} />
            <Route path="/docs" element={<ApiDocs />} />
            <Route path="*" element={<Navigate to="/dashboard" replace />} />
          </Routes>
        </Content>
      </Layout>
    </Layout>
  );
}

export default function App() {
  const location = useLocation();

  if (location.pathname === '/login') {
    return (
      <Routes>
        <Route path="/login" element={<Login />} />
        <Route path="*" element={<Navigate to="/login" replace />} />
      </Routes>
    );
  }

  if (!tokenStore.getAccess()) {
    return <Navigate to="/login" replace />;
  }

  return <MainLayout />;
}
