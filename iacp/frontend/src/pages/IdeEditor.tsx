import { useEffect, useState, useCallback, useRef } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Tree, Spin, Typography, Tag, App, Select, Button, Space } from 'antd';
import { FolderOutlined, FileOutlined, SaveOutlined } from '@ant-design/icons';
import type { DataNode } from 'antd/es/tree';
import Editor from '@monaco-editor/react';
import '../monacoSetup';
import { projectApi } from '../api';

interface ProjectOption {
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

const LANG: Record<string, string> = {
  py: 'python',
  js: 'javascript',
  ts: 'typescript',
  tsx: 'typescript',
  java: 'java',
  go: 'go',
  rs: 'rust',
  c: 'c',
  cpp: 'cpp',
  h: 'c',
  html: 'html',
  css: 'css',
  json: 'json',
  xml: 'xml',
  yaml: 'yaml',
  yml: 'yaml',
  md: 'markdown',
  sql: 'sql',
  sh: 'shell',
  ps1: 'powershell',
  toml: 'ini',
  ini: 'ini',
  env: 'dotenv',
};

function getLang(fn: string) {
  return LANG[fn.split('.').pop()?.toLowerCase() || ''] || 'plaintext';
}

export default function IdeEditor() {
  const [searchParams] = useSearchParams();
  const { message } = App.useApp();
  const [projects, setProjects] = useState<ProjectOption[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState<string | undefined>(
    searchParams.get('project') || undefined,
  );
  const [projectName, setProjectName] = useState('');
  const [treeData, setTreeData] = useState<DataNode[]>([]);
  const [rawTree, setRawTree] = useState<TreeNode[]>([]);
  const [treeLoading, setTreeLoading] = useState(false);
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const [fileContent, setFileContent] = useState('');
  const [binaryFile, setBinaryFile] = useState<{ url: string; size: number } | null>(null);
  const [fileLoading, setFileLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [currentFilePath, setCurrentFilePath] = useState('');
  const [modified, setModified] = useState(false);
  const [expandedKeys, setExpandedKeys] = useState<string[]>([]);
  const [sidebarWidth, setSidebarWidth] = useState(320);
  const draggingRef = useRef(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const saveRef = useRef<() => void>(() => {});
  const fileRequestRef = useRef(0);

  useEffect(() => {
    projectApi
      .list(1, 200)
      .then(setProjects)
      .catch(() => {});
  }, []);

  const loadTree = useCallback(async () => {
    if (!selectedProjectId) return;
    setTreeLoading(true);
    fileRequestRef.current += 1;
    setSelectedFile(null);
    setCurrentFilePath('');
    setFileContent('');
    setBinaryFile(null);
    setModified(false);
    setFileLoading(false);
    try {
      const [projData, treeData] = await Promise.all([
        projectApi.get(selectedProjectId),
        projectApi.tree(selectedProjectId),
      ]);
      setProjectName(projData.name);
      const nodes: TreeNode[] = treeData.tree || [];
      setRawTree(nodes);
      setTreeData(toAntTree(nodes));
      setExpandedKeys(nodes.filter((n) => n.type === 'folder').map((n) => n.name));
    } catch {
      message.error('加载项目失败');
    } finally {
      setTreeLoading(false);
    }
  }, [selectedProjectId, message]);

  useEffect(() => {
    loadTree();
  }, [loadTree]);

  const onSelectFile = async (keys: React.Key[]) => {
    if (keys.length === 0) return;
    if (modified) {
      message.warning('当前文件有未保存修改，请先保存后再切换');
      return;
    }
    const key = String(keys[0]);
    const path = findFullPath(key, rawTree);
    // 节点 key 都由 rawTree 生成，路径必然可解析；项目已选才有文件树，防御分支在 UI 上不可达
    /* v8 ignore next 2 */
    if (!path || !selectedProjectId) return;
    const requestId = ++fileRequestRef.current;
    setSelectedFile(key);
    setCurrentFilePath(path);
    setModified(false);
    setBinaryFile(null);
    setFileLoading(true);
    try {
      const data = await projectApi.readFile(selectedProjectId, path);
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

  const handleSave = useCallback(async () => {
    if (!selectedProjectId || !currentFilePath || saving) return;
    if (!modified) {
      message.info('当前没有未保存内容');
      return;
    }
    setSaving(true);
    try {
      await projectApi.writeFile(selectedProjectId, currentFilePath, fileContent);
      setModified(false);
      message.success('保存成功');
    } catch {
      message.error('保存失败');
    } finally {
      setSaving(false);
    }
  }, [selectedProjectId, currentFilePath, fileContent, modified, saving, message]);

  saveRef.current = handleSave;

  const handleProjectChange = (projectId: string) => {
    if (modified) {
      message.warning('当前文件有未保存修改，请先保存后再切换项目');
      return;
    }
    setSelectedProjectId(projectId);
  };

  const handleDownload = async () => {
    // 下载按钮只在选中二进制文件时渲染，项目与路径必然存在
    /* v8 ignore next 2 */
    if (!selectedProjectId || !currentFilePath) return;
    try {
      const blob = await projectApi.downloadFile(selectedProjectId, currentFilePath);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      // 文件路径必然带文件名，'' 回退分支不可达
      /* v8 ignore next */
      a.download = currentFilePath.split('/').pop() || 'file';
      a.click();
      URL.revokeObjectURL(url);
    } catch {
      message.error('下载失败');
    }
  };

  const handleEditorChange = (value: string | undefined) => {
    setFileContent(value || '');
    setModified(true);
  };

  const handleMouseDown = (e: React.MouseEvent) => {
    e.preventDefault();
    draggingRef.current = true;
    const startX = e.clientX;
    const startWidth = sidebarWidth;
    const onMove = (ev: MouseEvent) => {
      // mouseup 时立即移除监听，拖动过程中 draggingRef 恒为 true
      /* v8 ignore next 2 */
      if (!draggingRef.current) return;
      setSidebarWidth(Math.max(200, Math.min(600, startWidth + ev.clientX - startX)));
    };
    const onUp = () => {
      draggingRef.current = false;
      document.removeEventListener('mousemove', onMove);
      document.removeEventListener('mouseup', onUp);
    };
    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', onUp);
  };

  return (
    <div
      ref={containerRef}
      style={{ height: 'calc(100vh - 112px)', display: 'flex', background: '#fff' }}
    >
      <div
        style={{
          width: sidebarWidth,
          minWidth: 200,
          background: '#f0eadc',
          overflow: 'auto',
          flexShrink: 0,
        }}
      >
        <div style={{ padding: 12 }}>
          <Select
            showSearch
            placeholder="搜索并选择项目"
            aria-label="选择项目"
            style={{ width: '100%' }}
            value={selectedProjectId}
            onChange={handleProjectChange}
            filterOption={(input, option) =>
              (option?.label as string)?.toLowerCase().includes(input.toLowerCase())
            }
            options={projects.map((p) => ({
              label: `${p.name}  (${p.file_count} 文件)`,
              value: p.id,
            }))}
            notFoundContent="暂无项目"
          />
        </div>
        {selectedProjectId && (
          <div
            style={{
              padding: '0 12px 8px',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
            }}
          >
            <Space>
              <Typography.Text strong>{projectName}</Typography.Text>
              <Tag color="blue">IDE</Tag>
            </Space>
            {selectedFile && !binaryFile && (
              <Button
                type="primary"
                size="small"
                icon={<SaveOutlined />}
                loading={saving}
                onClick={handleSave}
                disabled={!modified || saving}
              >
                {modified ? '保存 (Ctrl+S)' : '已保存'}
              </Button>
            )}
          </div>
        )}
        {treeLoading ? (
          <Spin style={{ display: 'block', margin: '20px auto' }} />
        ) : selectedProjectId ? (
          <Tree
            showIcon
            treeData={treeData}
            onSelect={onSelectFile}
            expandedKeys={expandedKeys}
            onExpand={(keys) => setExpandedKeys(keys as string[])}
            style={{ padding: '0 8px' }}
            blockNode
            titleRender={(node) => (
              <Typography.Text
                ellipsis={{ tooltip: String(node.title) }}
                style={{ maxWidth: '100%', fontSize: 13 }}
              >
                {node.title as string}
              </Typography.Text>
            )}
          />
        ) : (
          <div style={{ padding: 24, color: '#6b6455', textAlign: 'center' }}>请先选择项目</div>
        )}
      </div>
      <div
        onMouseDown={handleMouseDown}
        style={{
          width: 5,
          cursor: 'col-resize',
          background: '#e0d8c5',
          flexShrink: 0,
          transition: 'background 0.15s',
          borderLeft: '1px solid #d8d0bc',
          borderRight: '1px solid #d8d0bc',
        }}
      />
      <div style={{ flex: 1, overflow: 'hidden', background: '#1e1e1e', minWidth: 0 }}>
        {selectedFile ? (
          fileLoading ? (
            <Spin style={{ display: 'block', margin: '40px auto' }} />
          ) : binaryFile ? (
            <div
              style={{
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                justifyContent: 'center',
                height: '100%',
                gap: 12,
                color: '#aaa',
              }}
            >
              <Typography.Text style={{ color: '#aaa' }}>二进制文件不支持在线预览</Typography.Text>
              <Typography.Text style={{ color: '#777', fontSize: 12 }}>
                {binaryFile.size} 字节
              </Typography.Text>
              <Button type="primary" onClick={handleDownload}>
                下载文件
              </Button>
            </div>
          ) : (
            <Editor
              height="100%"
              language={getLang(selectedFile)}
              value={fileContent}
              onChange={handleEditorChange}
              theme="vs-dark"
              onMount={(editor) => {
                editor.addAction({
                  id: 'save-file',
                  label: 'Save File',
                  keybindings: [2048 | 49], // Ctrl+S
                  run: () => saveRef.current(),
                });
              }}
              options={{
                minimap: { enabled: false },
                fontSize: 14,
                wordWrap: 'on',
                scrollBeyondLastLine: false,
                automaticLayout: true,
                readOnly: saving,
              }}
            />
          )
        ) : (
          <div
            style={{
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'center',
              justifyContent: 'center',
              gap: 14,
              height: '100%',
              color: '#d8cfc0',
              fontSize: 15,
              letterSpacing: '0.08em',
              background:
                "linear-gradient(180deg, rgba(24, 21, 17, 0.72), rgba(24, 21, 17, 0.92)), url('/art/gen/ide.jpg') no-repeat center / cover",
            }}
          >
            <span
              style={{
                fontSize: 12,
                color: '#b28d4f',
                textTransform: 'uppercase',
                letterSpacing: '0.28em',
              }}
            >
              Scriptorium · 工作之案
            </span>
            <span>选择项目后，点击文件树中的文件查看内容</span>
            <span style={{ fontSize: 12, color: '#8a8272' }}>
              蜡板与铜笔静候于此——如昔日的缮写室，等待落笔。
            </span>
          </div>
        )}
      </div>
    </div>
  );
}
