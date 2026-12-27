BEGIN;
SELECT pg_temp.seed_two_tenants();

CREATE FUNCTION pg_temp.a(n integer) RETURNS uuid LANGUAGE sql IMMUTABLE AS $$
  SELECT ('a0000000-0000-0000-0000-' || lpad(n::text, 12, '0'))::uuid
$$;
CREATE FUNCTION pg_temp.b(n integer) RETURNS uuid LANGUAGE sql IMMUTABLE AS $$
  SELECT ('b0000000-0000-0000-0000-' || lpad(n::text, 12, '0'))::uuid
$$;

INSERT INTO app.document_batches (id,tenant_id,project_id,batch_type,created_by,addendum_seq,official_issued_date)
VALUES (pg_temp.a(10),pg_temp.a(0),pg_temp.a(2),'tender_init',pg_temp.a(1),NULL,NULL),
       (pg_temp.a(11),pg_temp.a(0),pg_temp.a(2),'bid',pg_temp.a(1),NULL,NULL),
       (pg_temp.a(12),pg_temp.a(0),pg_temp.a(2),'addendum',pg_temp.a(1),1,current_date);
INSERT INTO app.documents (tenant_id,project_id,batch_id,file_name,storage_path,sha256,page_count)
SELECT tenant_id,project_id,id,'测试.pdf',format('tenants/%s/projects/%s/%s.pdf',tenant_id,project_id,id),repeat('a',64),1
FROM app.document_batches;
UPDATE app.document_batches SET status='sealed';
INSERT INTO app.document_pages (tenant_id,document_id,page_no,parse_route,parse_status,page_content_sha256)
SELECT tenant_id,id,1,'native','ok',repeat('d',64) FROM app.documents WHERE batch_id=pg_temp.a(11);
INSERT INTO app.checkpoint_sets (id,tenant_id,project_id,source_batch_id)
VALUES (pg_temp.a(30),pg_temp.a(0),pg_temp.a(2),pg_temp.a(10));
INSERT INTO app.checkpoints (id,tenant_id,project_id,checkpoint_set_id,lineage_id,code,category,severity,summary,
                             content_hash,is_drill,source_refs_json,status)
VALUES (pg_temp.a(40),pg_temp.a(0),pg_temp.a(2),pg_temp.a(30),gen_random_uuid(),'CP-1','资格','red',
        '营业执照',repeat('a',64),false,'[{"page":1}]','locked');
INSERT INTO app.addendum_proposals (tenant_id,project_id,base_checkpoint_set_id,addendum_batch_id,base_lock_version)
VALUES (pg_temp.a(0),pg_temp.a(2),pg_temp.a(30),pg_temp.a(12),1);
SELECT pg_temp.must_fail('提案基准版号不可改','UPDATE app.addendum_proposals SET base_lock_version=2','不能修改');

SELECT pg_temp.ok('默认要求报价且项目约定为空对象',
    (SELECT quote_requirement='required' AND tender_switches_json='{}' FROM app.checkpoint_sets));
SELECT pg_temp.must_fail('开关不得为列表',$q$UPDATE app.checkpoint_sets SET tender_switches_json='[]'$q$,'check constraint');
SELECT pg_temp.must_fail('报价仅三态',$q$UPDATE app.checkpoint_sets SET quote_requirement='none'$q$,'check constraint');
CREATE FUNCTION pg_temp.prepare_review() RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO app.review_runs (id,tenant_id,project_id,is_drill,checkpoint_set_id,bid_batch_id,entry_mode)
    VALUES (pg_temp.a(90),pg_temp.a(0),pg_temp.a(2),false,pg_temp.a(30),pg_temp.a(11),'skip_stage1');
  UPDATE app.review_runs SET status='running',started_at=now();
  INSERT INTO app.review_jobs (tenant_id,run_id,job_type,target_id)
    VALUES (pg_temp.a(0),pg_temp.a(90),'check_checkpoint',pg_temp.a(40)),
           (pg_temp.a(0),pg_temp.a(90),'check_quotes',pg_temp.a(11));
  UPDATE app.review_jobs SET status='leased',worker_id='w',lease_expires_at=now()+interval '1 minute',attempt_count=1;
  UPDATE app.review_jobs SET status='succeeded';
END
$$;
SAVEPOINT draft;
SELECT pg_temp.prepare_review();
SELECT pg_temp.must_fail('冻结后报价不可改',
  $q$UPDATE app.checkpoint_sets SET status='superseded',quote_requirement='not_applicable'$q$,'不能修改');
SELECT pg_temp.must_fail('需报价且无总价不能完成',
  $q$UPDATE app.review_runs SET status='completed',finished_at=now()$q$,'报价核查失败');
INSERT INTO app.review_findings(tenant_id,run_id,finding_type,level)
VALUES(pg_temp.a(0),pg_temp.a(90),'check_failed','red');
SELECT pg_temp.step($q$UPDATE app.review_runs SET status='completed',finished_at=now()$q$,1);
ROLLBACK TO draft;
UPDATE app.checkpoint_sets SET quote_requirement='unknown';
SELECT pg_temp.prepare_review();
SELECT pg_temp.must_fail('未知且无总价不能完成',
  $q$UPDATE app.review_runs SET status='completed',finished_at=now()$q$,'报价核查失败');
ROLLBACK TO draft;
UPDATE app.checkpoint_sets SET quote_requirement='not_applicable';
SELECT pg_temp.prepare_review();
SELECT pg_temp.step($q$UPDATE app.review_runs SET status='completed',finished_at=now()$q$,1);
ROLLBACK TO draft;
UPDATE app.checkpoint_sets SET quote_requirement='not_applicable';
INSERT INTO app.tender_lot_limits(tenant_id,checkpoint_set_id,budget_amount) VALUES(pg_temp.a(0),pg_temp.a(30),10);
SELECT pg_temp.prepare_review();
SELECT pg_temp.must_fail('预算不能被不适用绕过',
  $q$UPDATE app.review_runs SET status='completed',finished_at=now()$q$,'报价核查失败');
ROLLBACK TO draft;
SET LOCAL ROLE app_web;
SELECT pg_temp.as_tenant(pg_temp.a(0)::text);
UPDATE app.checkpoint_sets SET tender_switches_json='{"allow_import":"yes"}',quote_requirement='unknown';
UPDATE app.checkpoint_sets SET status='locked',locked_by=pg_temp.a(1),locked_at=now();
SELECT pg_temp.must_fail('锁定后开关不能改',
  $q$UPDATE app.checkpoint_sets SET status='superseded',tender_switches_json='{}'$q$,'不能修改');
SELECT pg_temp.must_fail('未标记项目不入队',
  'INSERT INTO app.purge_jobs(tenant_id,project_id) VALUES(pg_temp.a(0),pg_temp.a(2))','已标记');
UPDATE app.projects SET purged_at=now();
INSERT INTO app.purge_jobs(tenant_id,project_id) VALUES(pg_temp.a(0),pg_temp.a(2));
SELECT pg_temp.must_fail('活动任务唯一',
  'INSERT INTO app.purge_jobs(tenant_id,project_id) VALUES(pg_temp.a(0),pg_temp.a(2))','duplicate key');
SELECT pg_temp.must_fail('Web 无法指定重试数',
  'INSERT INTO app.purge_jobs(tenant_id,project_id,max_attempts) VALUES(pg_temp.a(0),pg_temp.a(2),2)','permission denied');
SELECT pg_temp.must_fail('Web 不可改状态',$q$UPDATE app.purge_jobs SET status='failed'$q$,'permission denied');
SELECT pg_temp.as_tenant(pg_temp.b(0)::text);
SELECT pg_temp.ok('Web 不可看其他企业任务',NOT EXISTS(SELECT FROM app.purge_jobs));
-- 一、角色与受控函数
SELECT pg_temp.ok('出队和回收归专用角色，固定搜索路径，仅 Worker 可调用',
  (SELECT count(*) = 2 AND bool_and(p.proowner = 'job_dequeuer'::regrole AND p.prosecdef
       AND 'search_path=pg_catalog, app, pg_temp' = ANY(p.proconfig)
       AND has_function_privilege('app_worker', p.oid, 'EXECUTE')
       AND NOT has_function_privilege('app_web', p.oid, 'EXECUTE'))
     FROM pg_proc p WHERE p.oid IN ('app.dequeue_purge_job(text,integer)'::regprocedure,
                                    'app.reap_one_expired_purge_job()'::regprocedure)));
SELECT pg_temp.ok('三角色均无删除权限，出队角色无建表权限',
  NOT has_schema_privilege('job_dequeuer', 'app', 'CREATE')
  AND NOT EXISTS (SELECT FROM unnest(ARRAY['app_web','app_worker','job_dequeuer']) AS r
                   WHERE has_table_privilege(r::name, 'app.purge_jobs', 'DELETE')));

SET LOCAL ROLE job_dequeuer;
SELECT pg_temp.must_fail('不能读项目', 'SELECT * FROM app.projects', 'permission denied');
SELECT pg_temp.must_fail('不能读文件', 'SELECT * FROM app.documents', 'permission denied');
SELECT pg_temp.must_fail('不能读要点', 'SELECT * FROM app.checkpoints', 'permission denied');
SELECT pg_temp.must_fail('不能读提案', 'SELECT * FROM app.addendum_proposals', 'permission denied');
SELECT pg_temp.must_fail('不能改退避时间', 'UPDATE app.purge_jobs SET available_at=now()', 'permission denied');


SELECT pg_temp.must_fail('出队角色无权改回执',$q$UPDATE app.purge_jobs SET receipt_json='{}'$q$,'permission denied');
SELECT pg_temp.ok('出队角色不能登录或绕开行级安全',
  (SELECT NOT (rolcanlogin OR rolbypassrls OR rolsuper) FROM pg_roles WHERE rolname='job_dequeuer'));
SET LOCAL ROLE app_worker;
SELECT pg_temp.ok('Worker 仍受租户隔离',NOT EXISTS(SELECT FROM app.purge_jobs));
SELECT pg_temp.ok('跨租户领取只返回两列',
  (SELECT tenant_id=pg_temp.a(0) AND job_id IS NOT NULL AND to_jsonb(t)-'job_id'-'tenant_id'='{}'
   FROM app.dequeue_purge_job('first') t));
SELECT pg_temp.as_tenant(pg_temp.a(0)::text);
SELECT pg_temp.must_fail('租约禁止抢占',$q$UPDATE app.purge_jobs SET worker_id='second'$q$,'租约未过期');
SELECT pg_temp.must_fail('未复查不许宣称完成',
  $q$UPDATE app.purge_jobs SET status='completed',finished_at=now()$q$,'check constraint');
UPDATE app.purge_jobs SET lease_expires_at=now()-interval '1 second';
SELECT pg_temp.ok('过期任务重新领取', (SELECT count(*)=1 FROM app.dequeue_purge_job('second')));
RESET ROLE;
UPDATE app.purge_jobs SET max_attempts=attempt_count,lease_expires_at=now()-interval '1 second';
SET LOCAL ROLE app_worker;
SELECT pg_temp.must_fail('耗尽不再排队',
  $q$UPDATE app.purge_jobs SET status='pending',worker_id=NULL,lease_expires_at=NULL$q$,'重试次数');
SELECT pg_temp.ok('耗尽明确回收',(SELECT count(*)=1 FROM app.reap_one_expired_purge_job()));
SELECT pg_temp.must_fail('终态不可变','UPDATE app.purge_jobs SET last_error=NULL','已结束');
ROLLBACK;
