import { useCallback, useEffect, useState } from 'react';
import {
  App as AntApp,
  Button,
  Card,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
} from 'antd';
import { PlusOutlined, ReloadOutlined } from '@ant-design/icons';
import { permissionAdminApi, type PathRuleItem, type PermissionPoint } from '../api';
import { useI18n } from '../i18n';

/**
 * 权限管理页：权限点登记 + 路径→权限规则维护。
 * 规则变更实时生效（后端通过 Redis pubsub 通知各 worker 失效缓存）。
 */
export default function PermissionsPage() {
  const { message } = AntApp.useApp();
  const { t } = useI18n();
  const [points, setPoints] = useState<PermissionPoint[]>([]);
  const [rules, setRules] = useState<PathRuleItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [pointModalOpen, setPointModalOpen] = useState(false);
  const [ruleModalOpen, setRuleModalOpen] = useState(false);
  const [pointForm] = Form.useForm();
  const [ruleForm] = Form.useForm();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [p, r] = await Promise.all([
        permissionAdminApi.listPoints(),
        permissionAdminApi.listPathRules(),
      ]);
      setPoints(p.items);
      setRules(r.items);
    } catch (err) {
      const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      message.error(detail || t('common.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [message, t]);

  useEffect(() => {
    void load();
  }, [load]);

  const submitPoint = async () => {
    const values = await pointForm.validateFields();
    try {
      await permissionAdminApi.upsertPoint(values.key, values.label, values.resource || '');
      message.success(t('permissions.saved'));
      setPointModalOpen(false);
      pointForm.resetFields();
      void load();
    } catch (err) {
      const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      message.error(detail || t('common.saveFailed'));
    }
  };

  const submitRule = async () => {
    const values = await ruleForm.validateFields();
    try {
      await permissionAdminApi.upsertPathRule({
        prefix: values.prefix,
        method_scope: values.method_scope,
        permission: values.permission || '',
        enabled: values.enabled ?? true,
      });
      message.success(t('permissions.saved'));
      setRuleModalOpen(false);
      ruleForm.resetFields();
      void load();
    } catch (err) {
      const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      message.error(detail || t('common.saveFailed'));
    }
  };

  const pointColumns = [
    { title: t('permissions.key'), dataIndex: 'key', key: 'key' },
    { title: t('permissions.label'), dataIndex: 'label', key: 'label' },
    {
      title: t('permissions.resource'),
      dataIndex: 'resource',
      key: 'resource',
      render: (v: string) => (v ? <Tag>{v}</Tag> : '-'),
    },
    {
      title: '',
      key: 'actions',
      render: (_: unknown, record: PermissionPoint) => (
        <Popconfirm
          title={t('permissions.deleteConfirm')}
          onConfirm={async () => {
            try {
              await permissionAdminApi.deletePoint(record.key);
              message.success(t('permissions.deleted'));
              void load();
            } catch {
              message.error(t('common.deleteFailed'));
            }
          }}
        >
          <Button size="small" danger>
            {t('common.delete')}
          </Button>
        </Popconfirm>
      ),
    },
  ];

  const ruleColumns = [
    { title: t('permissions.prefix'), dataIndex: 'prefix', key: 'prefix' },
    {
      title: t('permissions.methodScope'),
      dataIndex: 'method_scope',
      key: 'method_scope',
      render: (v: string) => <Tag color="geekblue">{v}</Tag>,
    },
    {
      title: t('permissions.requiredPerm'),
      dataIndex: 'permission',
      key: 'permission',
      render: (v: string) => (v ? <Tag color="volcano">{v}</Tag> : t('permissions.loginOnly')),
    },
    {
      title: t('permissions.enabled'),
      dataIndex: 'enabled',
      key: 'enabled',
      render: (v: boolean) => (v ? t('common.yes') : t('common.no')),
    },
    {
      title: '',
      key: 'actions',
      render: (_: unknown, record: PathRuleItem) => (
        <Popconfirm
          title={t('permissions.deleteConfirm')}
          onConfirm={async () => {
            try {
              await permissionAdminApi.deletePathRule(record.id);
              message.success(t('permissions.deleted'));
              void load();
            } catch {
              message.error(t('common.deleteFailed'));
            }
          }}
        >
          <Button size="small" danger>
            {t('common.delete')}
          </Button>
        </Popconfirm>
      ),
    },
  ];

  return (
    <Space
      direction="vertical"
      size="large"
      style={{ width: '100%' }}
      aria-label={t('nav.permissions')}
    >
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/permissions.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Themis · 公正裁断</div>
          <h2 className="page-art-title">权限管理</h2>
          <p className="page-art-sub">如忒弥斯手中的天平——权限点与授权，皆衡之于法度。</p>
        </div>
      </div>
      <Card
        title={t('permissions.pointsTitle')}
        extra={
          <Space>
            <Button
              icon={<ReloadOutlined />}
              onClick={() => void load()}
              aria-label={t('common.refresh')}
            />
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setPointModalOpen(true)}>
              {t('permissions.addPoint')}
            </Button>
          </Space>
        }
      >
        <Table
          rowKey="key"
          size="small"
          loading={loading}
          columns={pointColumns}
          dataSource={points}
          pagination={false}
        />
      </Card>

      <Card
        title={t('permissions.rulesTitle')}
        extra={
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setRuleModalOpen(true)}>
            {t('permissions.addRule')}
          </Button>
        }
      >
        <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
          {t('permissions.rulesHint')}
        </Typography.Paragraph>
        <Table
          rowKey="id"
          size="small"
          loading={loading}
          columns={ruleColumns}
          dataSource={rules}
          pagination={false}
        />
      </Card>

      <Modal
        title={t('permissions.addPoint')}
        open={pointModalOpen}
        onOk={submitPoint}
        onCancel={() => setPointModalOpen(false)}
        okText={t('common.save')}
        cancelText={t('common.cancel')}
      >
        <Form form={pointForm} layout="vertical">
          <Form.Item
            name="key"
            label={t('permissions.key')}
            rules={[{ required: true, message: t('permissions.keyRequired') }]}
          >
            <Input placeholder="resource:action" />
          </Form.Item>
          <Form.Item name="label" label={t('permissions.label')}>
            <Input />
          </Form.Item>
          <Form.Item name="resource" label={t('permissions.resource')}>
            <Input />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={t('permissions.addRule')}
        open={ruleModalOpen}
        onOk={submitRule}
        onCancel={() => setRuleModalOpen(false)}
        okText={t('common.save')}
        cancelText={t('common.cancel')}
      >
        <Form
          form={ruleForm}
          layout="vertical"
          initialValues={{ method_scope: 'ALL', enabled: true }}
        >
          <Form.Item
            name="prefix"
            label={t('permissions.prefix')}
            rules={[{ required: true, message: t('permissions.prefixRequired') }]}
          >
            <Input placeholder="/api/v1/reports" />
          </Form.Item>
          <Form.Item name="method_scope" label={t('permissions.methodScope')}>
            <Select
              options={[
                { value: 'GET', label: 'GET（只读）' },
                { value: 'WRITE', label: 'WRITE（写入）' },
                { value: 'ALL', label: 'ALL（全部）' },
              ]}
            />
          </Form.Item>
          <Form.Item
            name="permission"
            label={t('permissions.requiredPerm')}
            help={t('permissions.permissionHint')}
          >
            <Input placeholder="report:read" />
          </Form.Item>
          <Form.Item name="enabled" label={t('permissions.enabled')} valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>
    </Space>
  );
}
