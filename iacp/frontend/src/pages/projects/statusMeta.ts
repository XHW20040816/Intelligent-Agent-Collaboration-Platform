// 产物状态：执行中 / 半成品 / 就绪 / 未全验 / 验证未通过
export const STATUS_META: Record<string, { color: string; label: string; tip: string }> = {
  building: {
    color: 'processing',
    label: '生成中',
    tip: '任务正在执行，已完成的节点产物会实时落盘',
  },
  partial: {
    color: 'warning',
    label: '半成品',
    tip: '任务失败或取消，已完成节点的代码已保留，可继续修改或续跑',
  },
  ready: { color: 'success', label: '就绪', tip: '全部节点完成，编译与已发现的测试全部通过' },
  unverified: {
    color: 'gold',
    label: '未全验',
    tip: '节点全部完成且没有编译错误，但验证有缺口（如未做类型/启动检查、测试未运行），结论不完整，详见验证结论',
  },
  broken: {
    color: 'error',
    label: '验证未通过',
    tip: '代码都生成了，但沙箱编译或测试验证失败，见下方错误',
  },
};
