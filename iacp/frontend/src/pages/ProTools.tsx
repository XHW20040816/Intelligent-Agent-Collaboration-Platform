import { useState } from 'react';
import {
  Alert,
  App as AntApp,
  Button,
  Card,
  Col,
  Form,
  Input,
  InputNumber,
  Row,
  Space,
  Typography,
} from 'antd';
import {
  CopyOutlined,
  DownloadOutlined,
  ExperimentOutlined,
  FileTextOutlined,
} from '@ant-design/icons';
import { proApi } from '../api';

/** 兼容 FastAPI 的 422 数组 detail 与普通字符串 detail */
function errorDetail(err: unknown, fallback: string): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === 'string' && detail) return detail;
  if (Array.isArray(detail) && detail.length) {
    const first = detail[0] as { msg?: string; loc?: unknown[] };
    if (typeof first?.msg === 'string') {
      const field = Array.isArray(first.loc) ? first.loc[first.loc.length - 1] : '';
      return field ? `${String(field)}: ${first.msg}` : first.msg;
    }
  }
  return (err as { message?: string })?.message || fallback;
}

function ResultPreview({
  value,
  filename,
}: {
  value: Record<string, unknown> | null;
  filename: string;
}) {
  const { message } = AntApp.useApp();
  if (!value) return null;
  const text = JSON.stringify(value, null, 2);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      message.success('草稿已复制到剪贴板');
    } catch {
      message.error('复制失败，请手动选择文本');
    }
  };

  const download = () => {
    const url = URL.createObjectURL(new Blob([text], { type: 'application/json' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <>
      <Space style={{ marginTop: 16 }}>
        <Button size="small" icon={<CopyOutlined />} onClick={copy}>
          复制 JSON
        </Button>
        <Button size="small" icon={<DownloadOutlined />} onClick={download}>
          下载草稿
        </Button>
      </Space>
      <pre
        style={{
          marginTop: 8,
          marginBottom: 0,
          padding: 12,
          maxHeight: 360,
          overflow: 'auto',
          background: '#faf7ef',
          border: '1px solid #e6ddc7',
          borderRadius: 6,
          fontSize: 12,
          whiteSpace: 'pre-wrap',
          wordBreak: 'break-all',
        }}
      >
        {text}
      </pre>
    </>
  );
}

export default function ProTools() {
  const { message } = AntApp.useApp();
  const [planForm] = Form.useForm();
  const [docForm] = Form.useForm();
  const [planLoading, setPlanLoading] = useState(false);
  const [docLoading, setDocLoading] = useState(false);
  const [planResult, setPlanResult] = useState<Record<string, unknown> | null>(null);
  const [docResult, setDocResult] = useState<Record<string, unknown> | null>(null);

  const handlePlan = async () => {
    let values: { topic: string; context?: string; max_rounds?: number };
    try {
      values = await planForm.validateFields();
    } catch {
      return;
    }
    setPlanLoading(true);
    try {
      const result = await proApi.draftPlan(
        values.topic.trim(),
        (values.context || '').trim(),
        values.max_rounds || 3,
      );
      setPlanResult(result);
      message.success('规划草稿已生成');
    } catch (err) {
      message.error(errorDetail(err, '规划草稿生成失败（模型可能未配置）'));
    } finally {
      setPlanLoading(false);
    }
  };

  const handleDocument = async () => {
    let values: { description: string; context?: string; filename?: string };
    try {
      values = await docForm.validateFields();
    } catch {
      return;
    }
    setDocLoading(true);
    try {
      const result = await proApi.generateDocument(
        values.description.trim(),
        (values.context || '').trim(),
        values.filename?.trim() || undefined,
      );
      setDocResult(result);
      message.success('文档草稿已生成');
    } catch (err) {
      message.error(errorDetail(err, '文档生成失败（模型可能未配置）'));
    } finally {
      setDocLoading(false);
    }
  };

  return (
    <div>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/knowledge.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Pro · 巧匠之器</div>
          <h2 className="page-art-title">Pro 能力</h2>
          <p className="page-art-sub">
            先以多轮审查打磨规划，再让多阶段流程落笔成文——结果仅作草稿预览，不直接写入任务。
          </p>
        </div>
      </div>

      <Row gutter={[16, 16]}>
        <Col xs={24} lg={12}>
          <Card
            title={
              <Space>
                <ExperimentOutlined />
                规划草稿（多轮审查）
              </Space>
            }
          >
            <Alert
              type="info"
              showIcon
              message="调用 /pro/plans/draft，返回结构化规划与审查意见，不会创建任务。"
              style={{ marginBottom: 16 }}
            />
            <Form form={planForm} layout="vertical" initialValues={{ max_rounds: 3 }}>
              <Form.Item
                name="topic"
                label="规划主题"
                rules={[{ required: true, message: '请输入规划主题' }]}
              >
                <Input placeholder="例如：为博客系统设计评论模块" />
              </Form.Item>
              <Form.Item name="context" label="补充上下文">
                <Input.TextArea rows={3} placeholder="技术栈、约束、已有模块等（可选）" />
              </Form.Item>
              <Form.Item
                name="max_rounds"
                label="审查轮数"
                tooltip="1-5 轮，轮数越多越慢，也会消耗更多模型配额"
              >
                <InputNumber min={1} max={5} style={{ width: 120 }} />
              </Form.Item>
              <Button type="primary" loading={planLoading} onClick={handlePlan}>
                生成规划草稿
              </Button>
            </Form>
            <ResultPreview value={planResult} filename="plan-draft.json" />
          </Card>
        </Col>

        <Col xs={24} lg={12}>
          <Card
            title={
              <Space>
                <FileTextOutlined />
                文档生成（多阶段）
              </Space>
            }
          >
            <Alert
              type="info"
              showIcon
              message="调用 /pro/documents/generate，返回文档内容与大纲，不写入知识库。"
              style={{ marginBottom: 16 }}
            />
            <Form form={docForm} layout="vertical">
              <Form.Item
                name="description"
                label="文档需求"
                rules={[{ required: true, message: '请输入文档需求' }]}
              >
                <Input placeholder="例如：编写接口设计说明，含鉴权与错误码" />
              </Form.Item>
              <Form.Item name="context" label="补充上下文">
                <Input.TextArea rows={3} placeholder="已有接口、读者对象等（可选）" />
              </Form.Item>
              <Form.Item name="filename" label="文件名（可选）">
                <Input placeholder="api-design.md" />
              </Form.Item>
              <Button type="primary" loading={docLoading} onClick={handleDocument}>
                生成文档草稿
              </Button>
            </Form>
            <ResultPreview value={docResult} filename="document-draft.json" />
          </Card>
        </Col>
      </Row>

      <Typography.Paragraph type="secondary" style={{ marginTop: 16 }}>
        这两条 Pro 接口只做结构化生成，进入执行链路需由 Pro 档任务消费，避免绕过项目治理与验证体系。
      </Typography.Paragraph>
    </div>
  );
}
