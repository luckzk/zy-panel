import { useCallback, useEffect, useState } from 'react';
import {
  Alert, AutoComplete, Button, Card, Form, Input, InputNumber, Modal, Popconfirm,
  Select, Space, Table, Tag, message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { listTenants, listTenantRegions, type TenantOption } from '../api/tenants';
import {
  createAliImage, deleteAliImage, importAliImage, listAliImages,
  listAliOssBuckets, listAliOssObjects,
  type AliImage, type AliOssBucket,
} from '../api/aliyun';
import { getProviderMeta } from '../providers/registry';

const meta = getProviderMeta('aliyun');

/** ImportImage 平台枚举（与后端/阿里云官方文档一致） */
const PLATFORMS = [
  'Aliyun', 'Anolis', 'CentOS', 'Ubuntu', 'CoreOS', 'SUSE', 'Debian', 'OpenSUSE',
  'FreeBSD', 'RedHat', 'Kylin', 'UOS', 'Fedora', 'Fedora CoreOS', 'CentOS Stream',
  'AlmaLinux', 'Rocky Linux', 'Gentoo', 'Customized Linux', 'Others Linux',
  'Windows Server 2022', 'Windows Server 2019', 'Windows Server 2016',
  'Windows Server 2012', 'Windows Server 2008', 'Windows Server 2003', 'Other Windows',
];

/** 阿里云镜像管理：自定义镜像列表 / 创建 / 删除 */
export default function AliyunImages() {
  const [tenants, setTenants] = useState<TenantOption[]>([]);
  const [tenantId, setTenantId] = useState<number>();
  const [regions, setRegions] = useState<{ value: string; label: string }[]>([]);
  const [regionId, setRegionId] = useState<string>();
  const [images, setImages] = useState<AliImage[]>([]);
  const [loading, setLoading] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [form] = Form.useForm();
  const [importOpen, setImportOpen] = useState(false);
  const [importing, setImporting] = useState(false);
  const [importForm] = Form.useForm();
  const [buckets, setBuckets] = useState<AliOssBucket[]>([]);
  const [objectKeys, setObjectKeys] = useState<string[]>([]);

  useEffect(() => {
    listTenants().then((ts) => {
      const alis = ts.filter((t) => t.provider === 'aliyun');
      setTenants(alis);
      if (alis.length > 0) setTenantId(alis[0].id);
    }).catch(() => setTenants([]));
  }, []);

  const fetchImages = useCallback(async (tid: number, region?: string) => {
    setLoading(true);
    try {
      setImages(await listAliImages(tid, region));
    } catch {
      message.error('查询失败');
    } finally {
      setLoading(false);
    }
  }, []);

  // 切租户时地域列表重拉、地域重置为新租户的存的地域，列表按新地域重查
  useEffect(() => {
    if (tenantId === undefined) return;
    listTenantRegions(tenantId)
      .then((rs) => setRegions(rs.map((r) => ({ value: r.id, label: r.name ? `${r.name}（${r.id}）` : r.id }))))
      .catch(() => setRegions([]));
    const t = tenants.find((x) => x.id === tenantId);
    setRegionId(t?.region || undefined);
  }, [tenantId]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (tenantId !== undefined) fetchImages(tenantId, regionId);
  }, [tenantId, regionId, fetchImages]);

  const onFinish = async (values: Record<string, string>) => {
    if (tenantId === undefined) return;
    if (!values.instance_id && !values.snapshot_id) {
      message.warning('实例 ID 和快照 ID 至少填一个');
      return;
    }
    await createAliImage(tenantId, {
      instance_id: values.instance_id || undefined,
      snapshot_id: values.snapshot_id || undefined,
      name: values.name,
      description: values.description || '',
      region_id: regionId,
    });
    message.success('镜像创建已提交（需等待状态变为可用）');
    setModalOpen(false);
    fetchImages(tenantId, regionId);
  };

  const doDelete = async (im: AliImage) => {
    if (tenantId === undefined) return;
    await deleteAliImage(tenantId, im.id, regionId);
    message.success('镜像已删除');
    fetchImages(tenantId, regionId);
  };

  /** 打开导入弹窗：拉 Bucket 列表（按当前地域过滤，location 为空的保留） */
  const openImport = async () => {
    if (tenantId === undefined) return;
    importForm.resetFields();
    importForm.setFieldsValue({
      format: 'QCOW2', platform: 'Others Linux', architecture: 'x86_64', os_type: 'linux',
    });
    setObjectKeys([]);
    setImportOpen(true);
    try {
      const bs = await listAliOssBuckets(tenantId);
      setBuckets(regionId ? bs.filter((b) => !b.location || b.location === regionId) : bs);
    } catch {
      setBuckets([]);
      message.error('Bucket 查询失败');
    }
  };

  /** 选 Bucket 后拉对象列表供选 key（也可手动填） */
  const onImportBucketChange = async (bucket: string) => {
    if (tenantId === undefined) return;
    try {
      const objs = await listAliOssObjects(tenantId, bucket);
      setObjectKeys(objs.filter((o) => o.type !== 'dir').map((o) => o.key));
    } catch {
      setObjectKeys([]);
    }
  };

  const onImportFinish = async (values: Record<string, string | number | undefined>) => {
    if (tenantId === undefined) return;
    setImporting(true);
    try {
      const r = await importAliImage(tenantId, {
        region_id: regionId,
        image_name: String(values.image_name),
        oss_bucket: String(values.oss_bucket),
        oss_object: String(values.oss_object),
        format: String(values.format),
        platform: String(values.platform),
        architecture: String(values.architecture),
        os_type: String(values.os_type),
        disk_image_size: values.disk_image_size ? Number(values.disk_image_size) : undefined,
      });
      message.success(`导入已提交（镜像 ${r.image_id}），状态变为可用后即可使用`);
      setImportOpen(false);
      fetchImages(tenantId, regionId);
    } catch {
      // 后端错误文案（含角色未授权引导）已由拦截器提示，这里不重复弹
    } finally {
      setImporting(false);
    }
  };

  const columns: ColumnsType<AliImage> = [
    { title: '镜像名称', dataIndex: 'name', key: 'name', width: 220, ellipsis: true },
    { title: '镜像 ID', dataIndex: 'id', key: 'id', width: 200, ellipsis: true },
    { title: '操作系统', dataIndex: 'os_name', key: 'os', width: 200, ellipsis: true },
    { title: '架构', dataIndex: 'architecture', key: 'arch', width: 90 },
    { title: '大小', dataIndex: 'size_gb', key: 'size', width: 90, render: (v) => `${v} GB` },
    {
      title: '状态', dataIndex: 'status', key: 'status', width: 110,
      render: (v: string) => <Tag color={v === 'Available' ? 'green' : 'processing'}>{v}</Tag>,
    },
    { title: '创建时间', dataIndex: 'created_at', key: 'created', width: 170 },
    {
      title: '操作', key: 'op', width: 100, fixed: 'right',
      render: (_, r) => (
        <Popconfirm title={`确定删除镜像 ${r.name}？`} onConfirm={() => doDelete(r)}>
          <Button size="small" danger>删除</Button>
        </Popconfirm>
      ),
    },
  ];

  return (
    <div>
      <Card
        title={
          <Space>
            镜像管理
            <Tag color={meta.color}>{meta.short}</Tag>
          </Space>
        }
        extra={(
          <Space>
            <Button disabled={tenantId === undefined} onClick={openImport}>导入镜像</Button>
            <Button type="primary" disabled={tenantId === undefined} onClick={() => { form.resetFields(); setModalOpen(true); }}>创建镜像</Button>
          </Space>
        )}
      >
        <Space style={{ marginBottom: 16 }}>
          <Select
            style={{ width: 280 }}
            placeholder="选择阿里云租户"
            value={tenantId}
            onChange={setTenantId}
            options={tenants.map((t) => ({ value: t.id, label: `${t.name}（${t.region}）` }))}
          />
          <Select
            style={{ width: 280 }}
            placeholder="选择地域"
            value={regionId}
            onChange={setRegionId}
            options={regions}
            showSearch
            optionFilterProp="label"
          />
        </Space>
        <Table<AliImage>
          rowKey="id" columns={columns} dataSource={images} loading={loading}
          scroll={{ x: 1300 }} pagination={{ showTotal: (t) => `共 ${t} 个自定义镜像` }}
        />
      </Card>

      <Modal
        title="创建自定义镜像"
        open={modalOpen}
        onCancel={() => setModalOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={onFinish}>
          <Form.Item label="镜像名称" name="name" rules={[{ required: true }]}>
            <Input placeholder="如：web-server-20241014" />
          </Form.Item>
          <Form.Item label="来源实例 ID（与快照二选一）" name="instance_id" tooltip="从运行中/已停止的实例创建，需先停机保证数据一致性">
            <Input placeholder="i-xxxxxxxx" />
          </Form.Item>
          <Form.Item label="来源快照 ID（与实例二选一）" name="snapshot_id">
            <Input placeholder="s-xxxxxxxx" />
          </Form.Item>
          <Form.Item label="描述" name="description">
            <Input.TextArea rows={2} />
          </Form.Item>
          <Form.Item>
            <Button type="primary" htmlType="submit" block>创建</Button>
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="导入镜像（从 OSS 镜像文件）"
        open={importOpen}
        onCancel={() => setImportOpen(false)}
        footer={null}
        destroyOnClose
      >
        <Alert
          type="info" showIcon style={{ marginBottom: 16 }}
          message="镜像文件须先上传到与导入地域相同的 OSS Bucket（可在 OSS 页分片上传大文件）。首次导入需先在阿里云 RAM 控制台给 ECS 授权：创建角色 AliyunECSImageImportDefaultRole 并附加系统策略 AliyunECSImageImportRolePolicy，否则会报角色未授权错误。"
        />
        <Form form={importForm} layout="vertical" onFinish={onImportFinish}>
          <Form.Item label="镜像名称" name="image_name" rules={[{ required: true, message: '请输入镜像名称' }]}>
            <Input placeholder="如：my-server-20261207" />
          </Form.Item>
          <Form.Item label="OSS Bucket（当前地域）" name="oss_bucket" rules={[{ required: true, message: '请选择 Bucket' }]}>
            <Select
              placeholder="选择 Bucket" showSearch optionFilterProp="label"
              onChange={onImportBucketChange}
              options={buckets.map((b) => ({ value: b.name, label: `${b.name}（${b.location || '未知地域'}）` }))}
            />
          </Form.Item>
          <Form.Item label="镜像文件（对象 key）" name="oss_object" rules={[{ required: true, message: '请选择或填写对象 key' }]}>
            <AutoComplete
              placeholder="如：images/server.qcow2"
              options={objectKeys.map((k) => ({ value: k }))}
              filterOption={(input, option) => (option?.value ?? '').includes(input)}
            />
          </Form.Item>
          <Space style={{ display: 'flex' }} align="start">
            <Form.Item label="格式" name="format" rules={[{ required: true }]}>
              <Select style={{ width: 130 }} options={['RAW', 'VHD', 'QCOW2', 'VMDK'].map((v) => ({ value: v, label: v }))} />
            </Form.Item>
            <Form.Item label="架构" name="architecture" rules={[{ required: true }]}>
              <Select style={{ width: 130 }} options={['x86_64', 'arm64', 'i386'].map((v) => ({ value: v, label: v }))} />
            </Form.Item>
            <Form.Item label="系统类型" name="os_type" rules={[{ required: true }]}>
              <Select style={{ width: 130 }} options={[{ value: 'linux', label: 'Linux' }, { value: 'windows', label: 'Windows' }]} />
            </Form.Item>
          </Space>
          <Form.Item label="平台" name="platform" rules={[{ required: true }]}>
            <Select showSearch optionFilterProp="label" options={PLATFORMS.map((v) => ({ value: v, label: v }))} />
          </Form.Item>
          <Form.Item label="磁盘大小（GiB，可选）" name="disk_image_size" tooltip="导入后镜像的系统盘空间，须不小于镜像文件大小；不填由阿里云按镜像文件定">
            <InputNumber min={1} max={2048} style={{ width: '100%' }} placeholder="如：80" />
          </Form.Item>
          <Form.Item>
            <Button type="primary" htmlType="submit" block loading={importing}>开始导入</Button>
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
