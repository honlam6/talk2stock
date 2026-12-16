-- CI fixture: jshERP demo tenant 63 (read-only snapshot; used only by eval smoke gate)
SET NAMES utf8mb4;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_material` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `category_id` bigint DEFAULT NULL COMMENT '产品类型id',
  `name` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '名称',
  `mfrs` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '制造商',
  `model` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '型号',
  `standard` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '规格',
  `brand` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '品牌',
  `mnemonic` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '助记码',
  `color` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '颜色',
  `unit` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '单位-单个',
  `remark` varchar(500) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '备注',
  `img_name` varchar(1000) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '图片名称',
  `unit_id` bigint DEFAULT NULL COMMENT '单位Id',
  `expiry_num` int DEFAULT NULL COMMENT '保质期天数',
  `weight` decimal(24,6) DEFAULT NULL COMMENT '基础重量(kg)',
  `enabled` bit(1) DEFAULT NULL COMMENT '启用 0-禁用  1-启用',
  `other_field1` varchar(500) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '自定义1',
  `other_field2` varchar(500) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '自定义2',
  `other_field3` varchar(500) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '自定义3',
  `enable_serial_number` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '是否开启序列号，0否，1是',
  `enable_batch_number` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '是否开启批号，0否，1是',
  `position` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '仓位货架',
  `attribute` varchar(1000) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '多属性信息',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `FK675951272AB6672C` (`category_id`) USING BTREE,
  KEY `UnitId` (`unit_id`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=1156 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=DYNAMIC COMMENT='产品表';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_material` VALUES (1151,NULL,'可口可乐 500ml',NULL,'500ml*24','',NULL,NULL,NULL,'瓶',NULL,NULL,21,NULL,NULL,_binary '',NULL,NULL,NULL,'0','0',NULL,'{}',63,'0');
INSERT INTO `jsh_material` VALUES (1152,NULL,'农夫山泉 550ml',NULL,'550ml*24','',NULL,NULL,NULL,'瓶',NULL,NULL,21,NULL,NULL,_binary '',NULL,NULL,NULL,'0','0',NULL,'{}',63,'0');
INSERT INTO `jsh_material` VALUES (1153,NULL,'维达抽纸 3层*24包',NULL,'3层*24包','',NULL,NULL,NULL,'箱',NULL,NULL,22,NULL,NULL,_binary '',NULL,NULL,NULL,'0','0',NULL,'{}',63,'0');
INSERT INTO `jsh_material` VALUES (1154,NULL,'牛皮纸 80g',NULL,'1.2m*100m','',NULL,NULL,NULL,'卷',NULL,NULL,24,NULL,NULL,_binary '',NULL,NULL,NULL,'0','0',NULL,'{}',63,'0');
INSERT INTO `jsh_material` VALUES (1155,NULL,'康师傅红烧牛肉面',NULL,'桶装*12','',NULL,NULL,NULL,'箱',NULL,NULL,22,NULL,NULL,_binary '',NULL,NULL,NULL,'0','0',NULL,'{}',63,'0');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_depot` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `name` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '仓库名称',
  `address` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '仓库地址',
  `warehousing` decimal(24,6) DEFAULT NULL COMMENT '仓储费',
  `truckage` decimal(24,6) DEFAULT NULL COMMENT '搬运费',
  `type` int DEFAULT NULL COMMENT '类型',
  `sort` varchar(10) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '排序',
  `remark` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '描述',
  `principal` bigint DEFAULT NULL COMMENT '负责人',
  `enabled` bit(1) DEFAULT NULL COMMENT '启用',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_Flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  `is_default` bit(1) DEFAULT NULL COMMENT '是否默认',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=61 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=DYNAMIC COMMENT='仓库表';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_depot` VALUES (14,'总仓','dizhi',12.000000,12.000000,0,'10','描述',131,_binary '',63,'0',_binary '');
INSERT INTO `jsh_depot` VALUES (15,'门店仓','地址100',555.000000,666.000000,0,'20','dfdf',131,_binary '',63,'0',_binary '\0');
INSERT INTO `jsh_depot` VALUES (17,'退货仓','123123',123.000000,123.000000,0,'30','123',131,_binary '',63,'0',_binary '\0');
INSERT INTO `jsh_depot` VALUES (19,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (20,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (21,'PROBE_DEP_1797152621','新地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (22,'OMNI_D_52810','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (23,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (24,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (25,'OMNI_D_80373','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (26,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (27,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (28,'OMNITEST-冷链仓','广州',NULL,NULL,0,NULL,NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (29,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (30,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (31,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (32,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (33,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (34,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (35,'OMNI_D_72817','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (36,'OMNI_D_73701','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (37,'OMNI_D_73932','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (38,'OMNI_D_73988','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (39,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (40,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (41,'OMNI_D_74808','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (42,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (43,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (44,'OMNI_D_75794','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (45,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (46,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (47,'OMNI_D_76507','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (48,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (49,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (50,'OMNI_D_4721','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (51,'OMNI_D_5559','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (52,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (53,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (54,'OMNI_D_9735','已修改地址',NULL,NULL,0,NULL,NULL,NULL,_binary '\0',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (55,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (56,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (57,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (58,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (59,'成品仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
INSERT INTO `jsh_depot` VALUES (60,'原料仓',NULL,NULL,NULL,0,'1',NULL,NULL,_binary '',63,'1',_binary '\0');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_supplier` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `supplier` varchar(255) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci NOT NULL COMMENT '供应商名称',
  `contacts` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '联系人',
  `phone_num` varchar(30) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '联系电话',
  `email` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '电子邮箱',
  `description` varchar(500) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '备注',
  `isystem` tinyint DEFAULT NULL COMMENT '是否系统自带 0==系统 1==非系统',
  `type` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '类型',
  `enabled` bit(1) DEFAULT NULL COMMENT '启用',
  `advance_in` decimal(24,6) DEFAULT '0.000000' COMMENT '预收款',
  `begin_need_get` decimal(24,6) DEFAULT NULL COMMENT '期初应收',
  `begin_need_pay` decimal(24,6) DEFAULT NULL COMMENT '期初应付',
  `all_need_get` decimal(24,6) DEFAULT NULL COMMENT '累计应收',
  `all_need_pay` decimal(24,6) DEFAULT NULL COMMENT '累计应付',
  `fax` varchar(30) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '传真',
  `telephone` varchar(30) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '手机',
  `address` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '地址',
  `tax_num` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '纳税人识别号',
  `bank_name` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '开户行',
  `account_number` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '账号',
  `tax_rate` decimal(24,6) DEFAULT NULL COMMENT '税率',
  `sort` varchar(10) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '排序',
  `creator` bigint DEFAULT NULL COMMENT '操作员',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `type` (`type`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=449 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=DYNAMIC COMMENT='供应商/客户信息表';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_supplier` VALUES (445,'美宜佳商贸',NULL,NULL,NULL,NULL,NULL,'供应商',_binary '',0.000000,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,63,'0');
INSERT INTO `jsh_supplier` VALUES (446,'玖龙纸业',NULL,NULL,NULL,NULL,NULL,'供应商',_binary '',0.000000,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,63,'0');
INSERT INTO `jsh_supplier` VALUES (447,'永辉超市',NULL,NULL,NULL,NULL,NULL,'客户',_binary '',0.000000,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,63,'0');
INSERT INTO `jsh_supplier` VALUES (448,'张记便利店',NULL,NULL,NULL,NULL,NULL,'客户',_binary '',0.000000,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,63,'0');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_account` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `name` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '名称',
  `serial_no` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '编号',
  `initial_amount` decimal(24,6) DEFAULT NULL COMMENT '期初金额',
  `current_amount` decimal(24,6) DEFAULT NULL COMMENT '当前余额',
  `remark` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '备注',
  `enabled` bit(1) DEFAULT NULL COMMENT '启用',
  `sort` varchar(10) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '排序',
  `is_default` bit(1) DEFAULT NULL COMMENT '是否默认',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=25 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=DYNAMIC COMMENT='账户信息';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_account` VALUES (17,'对公基本户','6222020200018891',1000.000000,999999.000000,'aabb',_binary '','10',_binary '',63,'0');
INSERT INTO `jsh_account` VALUES (18,'微信对公收款','WX-PAY-8801',500.000000,-88888.000000,'bbbb',_binary '','20',_binary '\0',63,'0');
INSERT INTO `jsh_account` VALUES (24,'支付宝商户号','ALI-BIZ-9902',8000.000000,8000.000000,NULL,_binary '','30',_binary '\0',63,'0');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_organization` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `org_no` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '部门编号',
  `org_abr` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '部门简称',
  `parent_id` bigint DEFAULT NULL COMMENT '父部门id',
  `sort` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '部门显示顺序',
  `remark` varchar(500) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '备注',
  `create_time` datetime DEFAULT NULL COMMENT '创建时间',
  `update_time` datetime DEFAULT NULL COMMENT '更新时间',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=24 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=DYNAMIC COMMENT='部门表';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_organization` VALUES (12,'001','测试部门',NULL,'2','aaaa2','2019-12-28 12:13:01','2019-12-28 12:13:01',63,'0');
INSERT INTO `jsh_organization` VALUES (13,'jg1','部门1',12,'3','','2020-07-21 00:09:57','2020-07-21 00:10:22',63,'0');
INSERT INTO `jsh_organization` VALUES (14,'12','部门2',13,'4','','2020-07-21 22:45:42','2021-02-15 22:18:30',63,'0');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_system_config` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `company_name` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '公司名称',
  `company_contacts` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '公司联系人',
  `company_address` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '公司地址',
  `company_tel` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '公司电话',
  `company_fax` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '公司传真',
  `company_post_code` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '公司邮编',
  `sale_agreement` varchar(500) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '销售协议',
  `depot_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '仓库启用标记，0未启用，1启用',
  `customer_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '客户启用标记，0未启用，1启用',
  `minus_stock_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '负库存启用标记，0未启用，1启用',
  `purchase_by_sale_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '以销定购启用标记，0未启用，1启用',
  `multi_level_approval_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '多级审核启用标记，0未启用，1启用',
  `multi_bill_type` varchar(200) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '流程类型，可多选',
  `force_approval_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '强审核启用标记，0未启用，1启用',
  `update_unit_price_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '1' COMMENT '更新单价启用标记，0未启用，1启用',
  `over_link_bill_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '超出关联单据启用标记，0未启用，1启用',
  `in_out_manage_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '出入库管理启用标记，0未启用，1启用',
  `multi_account_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '多账户启用标记，0未启用，1启用',
  `move_avg_price_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '移动平均价启用标记，0未启用，1启用',
  `audit_print_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '先审核后打印启用标记，0未启用，1启用',
  `zero_change_amount_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '零收付款启用标记，0未启用，1启用',
  `customer_static_price_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '客户静态单价启用标记，0未启用，1启用',
  `material_price_tax_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '商品价格含税启用标记，0未启用，1启用',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=12 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=COMPACT COMMENT='系统参数';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_system_config` VALUES (11,'华联商贸有限公司','小李','地址1','12345678',NULL,NULL,'注：本单为我公司与客户约定账期内结款的依据，由客户或其单位员工签字生效，并承担法律责任。','0','0','1','0','0','','0','1','0','0','0','0','0','0','0','0',63,'0');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_depot_head` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `type` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '类型(出库/入库)',
  `sub_type` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '出入库分类',
  `default_number` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '初始票据号',
  `number` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '票据号',
  `create_time` datetime DEFAULT NULL COMMENT '创建时间',
  `oper_time` datetime DEFAULT NULL COMMENT '出入库时间',
  `organ_id` bigint DEFAULT NULL COMMENT '供应商id',
  `creator` bigint DEFAULT NULL COMMENT '操作员',
  `account_id` bigint DEFAULT NULL COMMENT '账户id',
  `change_amount` decimal(24,6) DEFAULT NULL COMMENT '变动金额(收款/付款)',
  `back_amount` decimal(24,6) DEFAULT NULL COMMENT '找零金额',
  `total_price` decimal(24,6) DEFAULT NULL COMMENT '合计金额',
  `pay_type` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '付款类型(现金、记账等)',
  `bill_type` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '单据类型',
  `remark` varchar(1000) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '备注',
  `file_name` varchar(1000) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '附件名称',
  `sales_man` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '销售员（可以多个）',
  `account_id_list` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '多账户ID列表',
  `account_money_list` varchar(200) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '多账户金额列表',
  `discount` decimal(24,6) DEFAULT NULL COMMENT '优惠率',
  `discount_money` decimal(24,6) DEFAULT NULL COMMENT '优惠金额',
  `discount_last_money` decimal(24,6) DEFAULT NULL COMMENT '优惠后金额',
  `other_money` decimal(24,6) DEFAULT NULL COMMENT '销售或采购费用合计',
  `deposit` decimal(24,6) DEFAULT NULL COMMENT '订金',
  `last_deposit` decimal(24,6) DEFAULT NULL COMMENT '剩余订金',
  `debt` decimal(24,6) DEFAULT NULL COMMENT '本次欠款',
  `last_debt` decimal(24,6) DEFAULT NULL COMMENT '最终欠款',
  `status` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '状态，0未审核、1已审核、2完成采购|销售、3部分采购|销售、9审核中',
  `purchase_status` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '采购状态，0未采购、2完成采购、3部分采购',
  `source` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '单据来源，0-pc，1-手机',
  `link_number` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '关联订单号',
  `link_apply` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '关联请购单',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `FK2A80F214B610FC06` (`organ_id`) USING BTREE,
  KEY `FK2A80F214AAE50527` (`account_id`) USING BTREE,
  KEY `number` (`number`) USING BTREE,
  KEY `link_number` (`link_number`) USING BTREE,
  KEY `creator` (`creator`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=1724 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=DYNAMIC COMMENT='单据主表';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_depot_head` VALUES (1686,'入库','采购',NULL,'00000002144','2026-12-15 16:41:55','2026-11-25 10:30:00',445,63,17,-240.000000,NULL,-240.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,240.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1687,'出库','销售',NULL,'00000002145','2026-12-15 16:41:55','2026-11-27 10:30:00',448,63,18,500.000000,NULL,1050.000000,'月结',NULL,'',NULL,NULL,'','',NULL,NULL,1050.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1688,'出库','销售',NULL,'00000002146','2026-12-15 16:41:56','2026-12-12 10:30:00',448,63,17,800.000000,NULL,800.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,800.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1689,'出库','销售',NULL,'00000002147','2026-12-15 16:41:57','2026-12-13 10:30:00',447,63,17,120.000000,NULL,120.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,120.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1690,'入库','销售退货',NULL,'00000002148','2026-12-15 16:41:57','2026-12-14 10:30:00',447,63,17,-30.000000,NULL,-30.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,30.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1691,'出库','销售',NULL,'00000002149','2026-12-15 16:41:57','2026-12-13 10:30:00',448,63,18,0.000000,NULL,460.000000,'月结',NULL,'',NULL,NULL,'','',NULL,NULL,460.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1692,'入库','采购',NULL,'00000002150','2026-12-15 16:41:57','2026-12-14 10:30:00',446,63,18,-300.000000,NULL,-630.000000,'月结',NULL,'',NULL,NULL,'','',NULL,NULL,630.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1693,'入库','采购',NULL,'00000002151','2026-12-15 16:41:57','2026-12-14 10:30:00',446,63,17,-1180.000000,NULL,-1180.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,1180.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1694,'出库','采购退货',NULL,'00000002152','2026-12-15 16:41:57','2026-12-15 10:30:00',446,63,17,236.000000,NULL,236.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,236.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1695,'出库','销售',NULL,'00000002153','2026-12-15 16:41:57','2026-12-15 10:30:00',447,63,17,10.000000,NULL,30.000000,'月结',NULL,'',NULL,NULL,'','',NULL,NULL,30.000000,NULL,NULL,0.000000,NULL,5.000000,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1696,'出库','销售',NULL,'00000002154','2026-12-15 16:41:57','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1697,'出库','销售',NULL,'00000002155','2026-12-15 16:41:57','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1698,'出库','销售',NULL,'00000002156','2026-12-15 16:41:58','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1699,'出库','销售',NULL,'00000002157','2026-12-15 16:41:59','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1700,'出库','销售',NULL,'00000002158','2026-12-15 16:41:59','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1701,'出库','销售',NULL,'00000002159','2026-12-15 16:41:59','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1702,'出库','销售',NULL,'00000002160','2026-12-15 16:41:59','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1703,'出库','销售',NULL,'00000002161','2026-12-15 16:41:59','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1704,'出库','销售',NULL,'00000002162','2026-12-15 16:41:59','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1705,'出库','销售',NULL,'00000002163','2026-12-15 16:41:59','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1706,'出库','销售',NULL,'00000002164','2026-12-15 16:41:59','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1707,'出库','销售',NULL,'00000002165','2026-12-15 16:41:59','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1708,'出库','销售',NULL,'00000002166','2026-12-15 16:41:59','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1709,'出库','销售',NULL,'00000002167','2026-12-15 16:42:00','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1710,'出库','销售',NULL,'00000002168','2026-12-15 16:42:01','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1711,'出库','销售',NULL,'00000002169','2026-12-15 16:42:01','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1712,'出库','销售',NULL,'00000002170','2026-12-15 16:42:01','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1713,'出库','销售',NULL,'00000002171','2026-12-15 16:42:01','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1714,'出库','销售',NULL,'00000002172','2026-12-15 16:42:01','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1715,'出库','销售',NULL,'00000002173','2026-12-15 16:42:02','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1716,'出库','销售',NULL,'00000002174','2026-12-15 16:42:03','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1717,'出库','销售',NULL,'00000002175','2026-12-15 16:42:03','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1718,'出库','销售',NULL,'00000002176','2026-12-15 16:42:03','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1719,'出库','销售',NULL,'00000002177','2026-12-15 16:42:03','2026-12-15 10:30:00',447,63,17,2.000000,NULL,2.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,2.000000,NULL,NULL,0.000000,NULL,NULL,'1','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1720,'出库','销售',NULL,'00000002178','2026-12-15 16:42:03','2026-12-15 10:30:00',447,63,17,15.000000,NULL,15.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,15.000000,NULL,NULL,0.000000,NULL,NULL,'0','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1721,'入库','采购',NULL,'00000002179','2026-12-15 16:42:03','2026-12-15 10:30:00',445,63,17,-590.000000,NULL,-590.000000,'现付',NULL,'',NULL,NULL,'','',NULL,NULL,590.000000,NULL,NULL,0.000000,NULL,NULL,'0','0','0',NULL,NULL,63,'0');
INSERT INTO `jsh_depot_head` VALUES (1722,'其它','采购订单','OMNITEST-CGDD01','OMNITEST-CGDD01','2026-12-15 16:44:04','2026-12-15 16:44:03',446,63,NULL,0.000000,NULL,-100.000000,'现付',NULL,'OMNITEST-order-to-bill',NULL,NULL,'','',NULL,NULL,100.000000,NULL,NULL,0.000000,NULL,NULL,'0','0','0',NULL,NULL,63,'1');
INSERT INTO `jsh_depot_head` VALUES (1723,'其它','销售订单','OMNITEST-XSDD01','OMNITEST-XSDD01','2026-12-15 16:44:04','2026-12-15 16:44:03',448,63,NULL,0.000000,NULL,100.000000,'现付',NULL,'OMNITEST-order-to-bill',NULL,NULL,'','',NULL,NULL,100.000000,NULL,NULL,0.000000,NULL,NULL,'0','0','0',NULL,NULL,63,'1');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_account_head` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `type` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '类型(支出/收入/收款/付款/转账)',
  `organ_id` bigint DEFAULT NULL COMMENT '单位Id(收款/付款单位)',
  `hands_person_id` bigint DEFAULT NULL COMMENT '经手人id',
  `creator` bigint DEFAULT NULL COMMENT '操作员',
  `change_amount` decimal(24,6) DEFAULT NULL COMMENT '变动金额(优惠/收款/付款/实付)',
  `discount_money` decimal(24,6) DEFAULT NULL COMMENT '优惠金额',
  `total_price` decimal(24,6) DEFAULT NULL COMMENT '合计金额',
  `account_id` bigint DEFAULT NULL COMMENT '账户(收款/付款)',
  `bill_no` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '单据编号',
  `bill_time` datetime DEFAULT NULL COMMENT '单据日期',
  `remark` varchar(1000) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '备注',
  `file_name` varchar(500) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '附件名称',
  `status` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '状态，0未审核、1已审核、9审核中',
  `source` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '单据来源，0-pc，1-手机',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `FK9F4C0D8DB610FC06` (`organ_id`) USING BTREE,
  KEY `FK9F4C0D8DAAE50527` (`account_id`) USING BTREE,
  KEY `FK9F4C0D8DC4170B37` (`hands_person_id`) USING BTREE,
  KEY `bill_no` (`bill_no`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=241 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=DYNAMIC COMMENT='财务主表';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_account_head` VALUES (240,'收款',447,NULL,63,15.000000,NULL,15.000000,17,'SK20261215164156577','2026-12-15 16:41:56','部分回款核销',NULL,'1','0',63,'0');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_material_current_stock` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `material_id` bigint DEFAULT NULL COMMENT '产品id',
  `depot_id` bigint DEFAULT NULL COMMENT '仓库id',
  `current_number` decimal(24,6) DEFAULT NULL COMMENT '当前库存数量',
  `current_unit_price` decimal(24,6) DEFAULT NULL COMMENT '当前单价',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `material_id` (`material_id`) USING BTREE,
  KEY `depot_id` (`depot_id`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=451 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=COMPACT COMMENT='产品当前库存';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_material_current_stock` VALUES (445,1151,14,61.000000,2.000000,63,'0');
INSERT INTO `jsh_material_current_stock` VALUES (446,1152,14,116.000000,0.000000,63,'0');
INSERT INTO `jsh_material_current_stock` VALUES (447,1155,14,55.000000,0.000000,63,'0');
INSERT INTO `jsh_material_current_stock` VALUES (448,1155,17,9.000000,0.000000,63,'0');
INSERT INTO `jsh_material_current_stock` VALUES (449,1153,14,15.000000,42.000000,63,'0');
INSERT INTO `jsh_material_current_stock` VALUES (450,1154,14,73.000000,118.000000,63,'0');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_material_initial_stock` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `material_id` bigint DEFAULT NULL COMMENT '产品id',
  `depot_id` bigint DEFAULT NULL COMMENT '仓库id',
  `number` decimal(24,6) DEFAULT NULL COMMENT '初始库存数量',
  `low_safe_stock` decimal(24,6) DEFAULT NULL COMMENT '最低库存数量',
  `high_safe_stock` decimal(24,6) DEFAULT NULL COMMENT '最高库存数量',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `material_id` (`material_id`) USING BTREE,
  KEY `depot_id` (`depot_id`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=409 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=COMPACT COMMENT='产品初始库存';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_material_initial_stock` VALUES (403,1151,14,336.000000,126.000000,378.000000,63,'0');
INSERT INTO `jsh_material_initial_stock` VALUES (404,1152,14,540.000000,204.000000,612.000000,63,'0');
INSERT INTO `jsh_material_initial_stock` VALUES (405,1155,14,65.000000,60.000000,180.000000,63,'0');
INSERT INTO `jsh_material_initial_stock` VALUES (406,1155,17,9.000000,0.000000,9.000000,63,'0');
INSERT INTO `jsh_material_initial_stock` VALUES (407,1153,14,0.000000,20.000000,60.000000,63,'0');
INSERT INTO `jsh_material_initial_stock` VALUES (408,1154,14,60.000000,12.000000,60.000000,63,'0');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_depot_item` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `header_id` bigint NOT NULL COMMENT '表头Id',
  `material_id` bigint NOT NULL COMMENT '商品Id',
  `material_extend_id` bigint DEFAULT NULL COMMENT '商品扩展id',
  `material_unit` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '商品单位',
  `sku` varchar(50) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '多属性',
  `oper_number` decimal(24,6) DEFAULT NULL COMMENT '数量',
  `basic_number` decimal(24,6) DEFAULT NULL COMMENT '基础数量，如kg、瓶',
  `unit_price` decimal(24,6) DEFAULT NULL COMMENT '单价',
  `purchase_unit_price` decimal(24,6) DEFAULT NULL COMMENT '采购单价',
  `tax_unit_price` decimal(24,6) DEFAULT NULL COMMENT '含税单价',
  `all_price` decimal(24,6) DEFAULT NULL COMMENT '金额',
  `remark` varchar(500) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '备注',
  `depot_id` bigint DEFAULT NULL COMMENT '仓库ID',
  `another_depot_id` bigint DEFAULT NULL COMMENT '调拨时，对方仓库Id',
  `tax_rate` decimal(24,6) DEFAULT NULL COMMENT '税率',
  `tax_money` decimal(24,6) DEFAULT NULL COMMENT '税额',
  `tax_last_money` decimal(24,6) DEFAULT NULL COMMENT '价税合计',
  `material_type` varchar(20) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '商品类型',
  `sn_list` varchar(2000) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '序列号列表',
  `batch_number` varchar(100) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '批号',
  `expiration_date` datetime DEFAULT NULL COMMENT '有效日期',
  `link_id` bigint DEFAULT NULL COMMENT '关联明细id',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `FK2A819F475D61CCF7` (`material_id`) USING BTREE,
  KEY `FK2A819F474BB6190E` (`header_id`) USING BTREE,
  KEY `FK2A819F479485B3F5` (`depot_id`) USING BTREE,
  KEY `FK2A819F47729F5392` (`another_depot_id`) USING BTREE,
  KEY `material_extend_id` (`material_extend_id`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=2120 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=DYNAMIC COMMENT='单据子表';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_depot_item` VALUES (2082,1686,1151,670,'箱',NULL,10.000000,120.000000,24.000000,NULL,NULL,240.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2083,1687,1151,670,'瓶',NULL,350.000000,350.000000,3.000000,24.000000,NULL,1050.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2084,1688,1152,671,'瓶',NULL,400.000000,400.000000,2.000000,NULL,NULL,800.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2085,1689,1151,670,'瓶',NULL,40.000000,40.000000,3.000000,24.000000,NULL,120.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2086,1690,1151,670,'瓶',NULL,10.000000,10.000000,3.000000,24.000000,NULL,30.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2087,1691,1155,674,'箱',NULL,10.000000,10.000000,46.000000,NULL,NULL,460.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2088,1692,1153,672,'箱',NULL,15.000000,15.000000,42.000000,NULL,NULL,630.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2089,1693,1154,673,'卷',NULL,10.000000,10.000000,118.000000,NULL,NULL,1180.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2090,1694,1154,673,'卷',NULL,2.000000,2.000000,118.000000,NULL,NULL,236.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2091,1695,1151,670,'瓶',NULL,10.000000,10.000000,3.000000,24.000000,NULL,30.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2092,1696,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2093,1697,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2094,1698,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2095,1699,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2096,1700,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2097,1701,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2098,1702,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2099,1703,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2100,1704,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2101,1705,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2102,1706,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2103,1707,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2104,1708,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2105,1709,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2106,1710,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2107,1711,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2108,1712,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2109,1713,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2110,1714,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2111,1715,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2112,1716,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2113,1717,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2114,1718,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2115,1719,1152,671,'瓶',NULL,1.000000,1.000000,2.000000,NULL,NULL,2.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2116,1720,1151,670,'瓶',NULL,5.000000,5.000000,3.000000,24.000000,NULL,15.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2117,1721,1154,673,'卷',NULL,5.000000,5.000000,118.000000,NULL,NULL,590.000000,NULL,14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'0');
INSERT INTO `jsh_depot_item` VALUES (2118,1722,1151,670,'瓶',NULL,50.000000,50.000000,2.000000,NULL,NULL,100.000000,'OMNITEST-eval',14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'1');
INSERT INTO `jsh_depot_item` VALUES (2119,1723,1151,670,'瓶',NULL,50.000000,50.000000,2.000000,NULL,NULL,100.000000,'OMNITEST-eval',14,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,63,'1');
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `jsh_account_item` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键',
  `header_id` bigint NOT NULL COMMENT '表头Id',
  `account_id` bigint DEFAULT NULL COMMENT '账户Id',
  `in_out_item_id` bigint DEFAULT NULL COMMENT '收支项目Id',
  `bill_id` bigint DEFAULT NULL COMMENT '单据id',
  `need_debt` decimal(24,6) DEFAULT NULL COMMENT '应收欠款',
  `finish_debt` decimal(24,6) DEFAULT NULL COMMENT '已收欠款',
  `each_amount` decimal(24,6) DEFAULT NULL COMMENT '单项金额',
  `remark` varchar(500) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT NULL COMMENT '单据备注',
  `tenant_id` bigint DEFAULT NULL COMMENT '租户id',
  `delete_flag` varchar(1) CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci DEFAULT '0' COMMENT '删除标记，0未删除，1删除',
  PRIMARY KEY (`id`) USING BTREE,
  KEY `FK9F4CBAC0AAE50527` (`account_id`) USING BTREE,
  KEY `FK9F4CBAC0C5FE6007` (`header_id`) USING BTREE,
  KEY `FK9F4CBAC0D203EDC5` (`in_out_item_id`) USING BTREE,
  KEY `bill_id` (`bill_id`) USING BTREE,
  KEY `tenant_id` (`tenant_id`) USING BTREE
) ENGINE=InnoDB AUTO_INCREMENT=266 DEFAULT CHARSET=utf8mb3 ROW_FORMAT=DYNAMIC COMMENT='财务子表';
/*!40101 SET character_set_client = @saved_cs_client */;
INSERT INTO `jsh_account_item` VALUES (265,240,NULL,NULL,1695,NULL,NULL,15.000000,'部分回款核销',63,'0');
