# 小米设备维护

部署文件为 custom_components/xiaomi_maintenance 和 examples/packages/floor_heat_watch.yaml。该包针对本宅的实体、锅炉和手机通知服务。首次加载组件需要重启 HA Core。配置与 Xiaomi Home v0.5.0 的选项表单对应。

## 验证及排错

在开发者工具的动作页执行以下预览。预览到确认页后会取消，保留原有家庭、控制模式与筛选。

```yaml
action: xiaomi_maintenance.update_devices
data:
  preview: true
```

预览返回 ok、count、added、removed 和 committed。家庭或筛选变化、清单为空、有设备移除、新增超过 5 台且超过原有数量的 10% 等情况会停止提交。遇到此类情况请通过 Xiaomi Home 的重新配置页面核对设备。插件升级后如果表单变化，重新验证预览。

## 日常行为

- Xiaomi Home Nightly Update 从当地时间 01:00 起每 5 分钟检查一次。锅炉、泵、阀门及需求均稳定关闭，控制无故障满 3 分钟后，使用小米选项流程更新并触发集成重载。06:00 仍在供暖时留站内提示。当天没空闲窗口会跳过，次日重新判断。
- input_text.xiaomi_device_update 记录当日执行结果。pending 用于安装时暂停定时提交。记录中的设备数为更新前清单数量。每日提交最多一次，故障恢复单独计数。
- Floor Heat Watch Recovery 每分钟检查八个房间和泵。温度 4 小时未上报，或同一设备温湿度和气压均连续 12 小时不变，按疑似数据停滞处理。HA 重启和设备重新注册可能重置时间戳。读数恢复仅表示 HA 可再次获取数据。
- 常规失联 5 分钟后先重载，30 分钟仍未恢复会更新设备列表。疑似停滞直接使用更新流程。10 分钟异常、第二次尝试和恢复稳定 3 分钟均有通知。故障恢复可在供暖期间执行，会暂时影响同一配置条目下的其他设备。
- Floor Heat Watch Temperature 按房间保留低温告警。独立停用夜间任务不会关闭故障恢复。要暂停所有重载，请同时停用前两条自动化。

## 安装前检查

定时更新依赖线上地暖配置中的 `binary_sensor.floor_heat_control_fault`、`binary_sensor.floor_heat_any_demand` 和 `binary_sensor.floor_heat_any_valve_on`。旧版示例缺少故障传感器时，定时任务会保持等待。请先核对这三个实体以及锅炉、泵和房间的实体映射。测试需要 PyYAML 和 Jinja2。
