import { useEffect, useState, useCallback, useRef } from 'react';
import { Navigate, Routes, Route, useLocation, useNavigate, useParams } from 'react-router-dom';
import { Layout, Tree, Spin, Typography, Tag, App as AntApp, Select, Button, Space, Card, ConfigProvider } from 'antd';
import { FolderOutlined, FileOutlined, CodeOutlined, ArrowLeftOutlined } from '@ant-design/icons';
import type { DataNode } from 'antd/es/tree';
import Editor from '@monaco-editor/react';
import { projectApi, tokenStore } from './api';
import Login from './Login';

const { Sider, Content, Header } = Layout;

interface ProjectLite {
  id: string;
  name: string;
  file_count: number;
}

interface TreeNode {
  name: string;
  type: 'file' | 'folder';
  children?: TreeNode[];
}

function toAntTree(nodes: TreeNode[], prefix = ''): DataNode[] {
  return nodes.map((n) => {
    const fullPath = prefix ? `${prefix}/${n.name}` : n.name;
    return {
      title: n.name,
      key: fullPath,
      icon: n.type === 'folder' ? <FolderOutlined /> : <FileOutlined />,
      isLeaf: n.type === 'file',
      children: n.children ? toAntTree(n.children, fullPath) : undefined,
      selectable: n.type === 'file',
    };
  });
}

function findFullPath(key: string, nodes: TreeNode[], prefix = ''): string {
  for (const n of nodes) {
    const currentPath = prefix ? `${prefix}/${n.name}` : n.name;
    if (currentPath === key) return currentPath;
    if (n.children) {
      const found = findFullPath(key, n.children, currentPath);
      if (found) return found;
    }
  }
  return '';
}

const LANG_MAP: Record<string, string> = {
  py: 'python', js: 'javascript', ts: 'typescript', tsx: 'typescript',
  java: 'java', go: 'go', rs: 'rust', c: 'c', cpp: 'cpp', h: 'c',
  html: 'html', css: 'css', json: 'json', xml: 'xml', yaml: 'yaml',
  yml: 'yaml', md: 'markdown', sql: 'sql', sh: 'shell',
  ps1: 'powershell', toml: 'ini', ini: 'ini', cfg: 'ini',
  dockerfile: 'dockerfile',
};

function getLanguage(filename: string): string {
  const ext = filename.split('.').pop()?.toLowerCase() || '';
  return LANG_MAP[ext] || 'plaintext';
}

// ─── 项目选择页 ────────────────────────────────────────

function ProjectSelect() {
  const navigate = useNavigate();
  const { message } = AntApp.useApp();
  const [projects, setProjects] = useState<ProjectLite[]>([]);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    setLoading(true);
    projectApi.list(1, 200)
      .then(setProjects)
      .catch(() => message.error('加载项目列表失败'))
      .finally(() => setLoading(false));
  }, [message]);

  return (
    <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', height: '100vh', background: '#f0f2f5' }}>
      <Card style={{ width: 480, textAlign: 'center' }} styles={{ body: { padding: 40 } }}>
        <Typography.Title level={3} style={{ marginBottom: 8 }}>
          <CodeOutlined style={{ marginRight: 8 }} />IACP IDE
        </Typography.Title>
        <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 24 }}>
          选择项目以在 IDE 中打开
        </Typography.Text>
        {loading ? (
          <Spin />
        ) : projects.length === 0 ? (
          <Typography.Text type="secondary">暂无项目，请先在平台中上传项目</Typography.Text>
        ) : (
          <Select
            showSearch
            size="large"
            placeholder="搜索项目名称..."
            style={{ width: '100%' }}
            onChange={(id) => navigate(`/ide/${id}`)}
            filterOption={(input, option) =>
              (option?.label as string)?.toLowerCase().includes(input.toLowerCase())
            }
            options={projects.map((p) => ({
              label: `${p.name}  (${p.file_count} 个文件)`,
              value: p.id,
            }))}
          />
        )}
      </Card>
    </div>
  );
}

// ─── IDE 编辑页 ────────────────────────────────────────

function IdeWorkspace() {
  const { id: projectId } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const { message } = AntApp.useApp();
  const [projectName, setProjectName] = useState('');
  const [treeData, setTreeData] = useState<DataNode[]>([]);
  const [rawTree, setRawTree] = useState<TreeNode[]>([]);
  const [loading, setLoading] = useState(false);
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const [fileContent, setFileContent] = useState('');
  const [binaryFile, setBinaryFile] = useState<{ url: string; size: number } | null>(null);
  const [selectedPath, setSelectedPath] = useState('');
  const [fileLoading, setFileLoading] = useState(false);
  const [expandedKeys, setExpandedKeys] = useState<string[]>([]);
  const fileRequestRef = useRef(0);

  const loadTree = useCallback(async () => {
    if (!projectId) return;
    setLoading(true);
    fileRequestRef.current += 1;
    setSelectedFile(null);
    setSelectedPath('');
    setFileContent('');
    setBinaryFile(null);
    setFileLoading(false);
    try {
      const [projData, treeData] = await Promise.all([
        projectApi.get(projectId),
        projectApi.tree(projectId),
      ]);
      setProjectName(projData.name || '项目');
      const nodes: TreeNode[] = treeData.tree || [];
      setRawTree(nodes);
      setTreeData(toAntTree(nodes));
      setExpandedKeys(nodes.filter((n) => n.type === 'folder').map((n) => n.name));
    } catch {
      message.error('加载项目失败');
    } finally {
      setLoading(false);
    }
  }, [projectId, message]);

  useEffect(() => { loadTree(); }, [loadTree]);

  const onSelectFile = async (keys: React.Key[]) => {
    if (keys.length === 0) return;
    const key = String(keys[0]);
    const path = findFullPath(key, rawTree);
    if (!path || !projectId) return;
    const requestId = ++fileRequestRef.current;
    setSelectedFile(key);
    setSelectedPath(path);
    setBinaryFile(null);
    setFileLoading(true);
    try {
      const data = await projectApi.readFile(projectId, path);
      if (requestId !== fileRequestRef.current) return;
      if (data.binary) {
        setBinaryFile({ url: data.download_url, size: data.size });
        setFileContent('');
      } else {
        setBinaryFile(null);
        setFileContent(data.content ?? '');
      }
    } catch {
      if (requestId !== fileRequestRef.current) return;
      setBinaryFile(null);
      setFileContent('');
      message.error('读取文件失败');
    } finally {
      if (requestId === fileRequestRef.current) setFileLoading(false);
    }
  };

  const handleDownload = async () => {
    if (!projectId || !selectedPath) return;
    try {
      const blob = await projectApi.downloadFile(projectId, selectedPath);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = selectedPath.split('/').pop() || 'file';
      a.click();
      URL.revokeObjectURL(url);
    } catch {
      message.error('下载失败');
    }
  };

  return (
    <Layout style={{ height: '100vh' }}>
      <Header style={{
        background: '#1e1e1e', padding: '0 16px', display: 'flex',
        alignItems: 'center', justifyContent: 'space-between', height: 48,
      }}>
        <Space>
          <Button
            type="text"
            icon={<ArrowLeftOutlined />}
            onClick={() => navigate('/')}
            style={{ color: '#ccc' }}
          />
          <Typography.Text style={{ color: '#fff', fontSize: 14 }} strong>
            {projectName}
          </Typography.Text>
          <Tag color="blue" style={{ marginLeft: 4 }}>IDE</Tag>
        </Space>
        <Typography.Text style={{ color: '#888', fontSize: 12 }}>
          {selectedFile || '—'}
        </Typography.Text>
      </Header>
      <Layout>
        <Sider width={280} style={{ background: '#fafafa', borderRight: '1px solid #e8e8e8', overflow: 'auto' }}>
          {loading ? (
            <Spin style={{ display: 'block', margin: '40px auto' }} />
          ) : (
            <Tree
              showIcon
              treeData={treeData}
              onSelect={onSelectFile}
              expandedKeys={expandedKeys}
              onExpand={(keys) => setExpandedKeys(keys as string[])}
              style={{ padding: 8 }}
              blockNode
            />
          )}
        </Sider>
        <Content style={{ overflow: 'hidden', background: '#1e1e1e' }}>
          {selectedFile ? (
            fileLoading ? (
              <Spin style={{ display: 'block', margin: '40px auto' }} />
            ) : binaryFile ? (
              <div style={{
                display: 'flex', flexDirection: 'column', alignItems: 'center',
                justifyContent: 'center', height: '100%', gap: 12, background: '#1e1e1e',
              }}>
                <Typography.Text style={{ color: '#aaa' }}>
                  二进制文件不支持在线预览
                </Typography.Text>
                <Typography.Text style={{ color: '#777', fontSize: 12 }}>
                  {binaryFile.size} 字节
                </Typography.Text>
                <Button type="primary" onClick={handleDownload}>下载文件</Button>
              </div>
            ) : (
              <Editor
                height="100%"
                language={getLanguage(selectedFile)}
                value={fileContent}
                theme="vs-dark"
                options={{
                  readOnly: true,
                  minimap: { enabled: true },
                  fontSize: 14,
                  wordWrap: 'on',
                  lineNumbers: 'on',
                  scrollBeyondLastLine: false,
                  automaticLayout: true,
                }}
              />
            )
          ) : (
            <div style={{
              display: 'flex', alignItems: 'center', justifyContent: 'center',
              height: '100%', color: '#666', fontSize: 16, background: '#1e1e1e',
            }}>
              点击左侧文件树中的文件以查看内容
            </div>
          )}
        </Content>
      </Layout>
    </Layout>
  );
}

// ─── 路由 ──────────────────────────────────────────────

export default function App() {
  const location = useLocation();

  if (location.pathname === '/login') {
    return (
      <ConfigProvider theme={{ token: { borderRadius: 6 } }}>
        <Login />
      </ConfigProvider>
    );
  }

  if (!tokenStore.getAccess()) {
    return <Navigate to="/login" replace />;
  }

  return (
    <ConfigProvider theme={{ token: { borderRadius: 6 } }}>
      <Routes>
        <Route path="/" element={<ProjectSelect />} />
        <Route path="/ide/:id" element={<IdeWorkspace />} />
      </Routes>
    </ConfigProvider>
  );
}
