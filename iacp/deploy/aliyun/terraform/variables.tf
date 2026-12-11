variable "region" {
  type        = string
  description = "地域，例如 cn-beijing / cn-hangzhou / cn-shanghai"
  default     = "cn-beijing"
}

variable "zone_id" {
  type        = string
  description = "可用区 ID，例如 cn-beijing-h；用 aliyun ecs DescribeZones 查"
}

variable "vpc_cidr" {
  type    = string
  default = "10.0.0.0/8"
}

variable "vswitch_cidr" {
  type    = string
  default = "10.0.1.0/24"
}

variable "instance_name" {
  type    = string
  default = "iacp-ecs"
}

variable "instance_type" {
  type        = string
  description = "ECS 规格；4C8G 可用 ecs.c7.xlarge（按量付费更适合演示验证）"
  default     = "ecs.c7.xlarge"
}

variable "ssh_key_name" {
  type        = string
  description = "已导入阿里云的密钥对名称（比明文密码安全）"
}

variable "rds_instance_type" {
  type        = string
  description = "RDS PostgreSQL 规格（如 pg.n2.2c.2m）；必须与地域/可用区实际可售规格一致，先 terraform plan 核对"
}

variable "rds_storage_gb" {
  type    = number
  default = 50
}

variable "rds_database" {
  type    = string
  default = "iacp"
}

variable "rds_account" {
  type    = string
  default = "iacp"
}

variable "redis_instance_class" {
  type        = string
  description = "Tair / Redis 规格（如 redis.m-g6.2xlarge），以 DescribeInstanceClasses 为准"
}

variable "oss_bucket_name" {
  type        = string
  description = "OSS Bucket 名，全局唯一，建议 iacp-artifacts-<账号后缀>"
}

variable "nas_storage_gb" {
  type    = number
  default = 100
}

variable "nas_zone_id" {
  type        = string
  description = "NAS 挂载点所在可用区，通常与 ECS 同可用区"
}

variable "environment" {
  type        = string
  description = "环境标识，写进所有计费资源的 tags，便于成本归属与清理"
  default     = "demo"
}

variable "expire_at" {
  type        = string
  description = "资源计划销毁日期（YYYY-MM-DD）；演练集群必须填，防止忘记 destroy 产生费用"
  default     = ""
}
