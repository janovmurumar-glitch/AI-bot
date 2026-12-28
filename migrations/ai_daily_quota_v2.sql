-- AI AssistantUz: opt-in v2 quota and Stars settlement. Run on BOT database, not RP DB.
-- Apply migration with the old bot stopped (or ensure all instances are on same version).
-- Afterwards set AI_DAILY_QUOTA_V2=true. Preserve existing 10/30/65 text allowances.
BEGIN;

CREATE TABLE IF NOT EXISTS public.ai_daily_usage_v2 (
  telegram_id bigint NOT NULL,
  usage_day date NOT NULL,
  used_units integer NOT NULL CHECK(used_units >= 0),
  PRIMARY KEY (telegram_id, usage_day)
);
CREATE TABLE IF NOT EXISTS public.ai_request_reservations_v2 (
  telegram_id bigint NOT NULL,
  request_key text NOT NULL CHECK(length(request_key) BETWEEN 1 AND 180),
  usage_day date NOT NULL,
  daily_units integer NOT NULL CHECK(daily_units >= 0),
  bonus_units integer NOT NULL CHECK(bonus_units >= 0),
  state text NOT NULL DEFAULT 'reserved' CHECK(state IN ('reserved','completed','refunded')),
  created_at timestamptz NOT NULL DEFAULT now(),
  settled_at timestamptz,
  PRIMARY KEY(telegram_id, request_key)
);
-- Ledger separates a Telegram charge ID from product names: a replay cannot credit twice.
CREATE TABLE IF NOT EXISTS public.ai_stars_receipts_v2 (
  charge_id text PRIMARY KEY,
  telegram_id bigint NOT NULL,
  product_key text NOT NULL,
  stars integer NOT NULL CHECK(stars > 0),
  credited_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE public.ai_daily_usage_v2 ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.ai_request_reservations_v2 ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.ai_stars_receipts_v2 ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.ai_daily_usage_v2, public.ai_request_reservations_v2, public.ai_stars_receipts_v2 FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.ai_daily_usage_v2, public.ai_request_reservations_v2, public.ai_stars_receipts_v2 TO service_role;

-- Match existing plan contract; the date is decided by PostgreSQL, not client.
CREATE OR REPLACE FUNCTION public.ai_quota_status_v2(p_telegram_id bigint, p_owner_id bigint)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog,public,pg_temp AS $$
DECLARE
  u public.bot_users%ROWTYPE;
  d date := (clock_timestamp() AT TIME ZONE 'Asia/Tashkent')::date;
  p text;
  cap integer;
  used integer;
BEGIN
  SELECT * INTO STRICT u FROM public.bot_users WHERE telegram_id=p_telegram_id;
  p := lower(coalesce(u.plan::text,'free'));
  IF p NOT IN ('student','pro') OR (u.plan_expires_at IS NOT NULL AND u.plan_expires_at::timestamptz <= clock_timestamp()) THEN
    p := 'free';
  END IF;
  cap := CASE p WHEN 'student' THEN 30 WHEN 'pro' THEN 65 ELSE 10 END;
  SELECT used_units INTO used FROM public.ai_daily_usage_v2 WHERE telegram_id=p_telegram_id AND usage_day=d;
  -- First v2 request on a cutover day inherits that day's legacy recorded requests.
  IF NOT FOUND THEN
    SELECT count(*)::integer INTO used FROM public.stats_events
    WHERE telegram_id=p_telegram_id AND event_type='ai_request'
      AND created_at >= (d::timestamp AT TIME ZONE 'Asia/Tashkent');
  END IF;
  RETURN jsonb_build_object(
    'plan',p,'role',u.role,'is_unlimited',coalesce(u.role::text='owner',false) OR p_telegram_id=p_owner_id,
    'daily_limit',cap,'used_24h',used,'remaining_24h',greatest(0,cap-used),
    'bonus_requests',greatest(0,coalesce(u.bonus_requests,0)),
    'plan_expires_at',CASE WHEN p='free' THEN NULL ELSE u.plan_expires_at::text END,
    'window','tashkent_day','usage_day',d);
END $$;

CREATE OR REPLACE FUNCTION public.ai_quota_reserve_v2(p_telegram_id bigint, p_request_key text, p_units integer, p_owner_id bigint)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog,public,pg_temp AS $$
DECLARE
  u public.bot_users%ROWTYPE;
  q jsonb;
  d date;
  daily integer;
  bonus integer;
BEGIN
  IF p_units IS NULL OR p_units NOT BETWEEN 1 AND 20 OR p_request_key IS NULL OR length(p_request_key) NOT BETWEEN 1 AND 180 THEN
    RAISE EXCEPTION 'Invalid quota request';
  END IF;
  -- Same lock order in every bonus writer and settlement function.
  SELECT * INTO STRICT u FROM public.bot_users WHERE telegram_id=p_telegram_id FOR UPDATE;
  IF EXISTS (SELECT 1 FROM public.ai_request_reservations_v2 WHERE telegram_id=p_telegram_id AND request_key=p_request_key) THEN
    RETURN jsonb_build_object('status','duplicate');
  END IF;
  q := public.ai_quota_status_v2(p_telegram_id,p_owner_id);
  d := (q->>'usage_day')::date;
  IF (q->>'is_unlimited')::boolean THEN
    daily := p_units;
  ELSE
    daily := least(p_units,(q->>'remaining_24h')::integer);
  END IF;
  bonus := p_units-daily;
  IF bonus > (q->>'bonus_requests')::integer THEN
    RETURN q || jsonb_build_object('status','denied');
  END IF;
  INSERT INTO public.ai_daily_usage_v2 (telegram_id,usage_day,used_units)
  VALUES(p_telegram_id,d,(q->>'used_24h')::integer+daily)
  ON CONFLICT(telegram_id,usage_day) DO UPDATE SET used_units=public.ai_daily_usage_v2.used_units+daily;
  UPDATE public.bot_users SET bonus_requests=greatest(0,coalesce(bonus_requests,0))-bonus WHERE telegram_id=p_telegram_id;
  INSERT INTO public.ai_request_reservations_v2 (telegram_id,request_key,usage_day,daily_units,bonus_units)
  VALUES(p_telegram_id,p_request_key,d,daily,bonus);
  RETURN jsonb_build_object('status','reserved');
END $$;

CREATE OR REPLACE FUNCTION public.ai_quota_finish_v2(p_telegram_id bigint,p_request_key text,p_delivered boolean)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog,public,pg_temp AS $$
DECLARE
  r public.ai_request_reservations_v2%ROWTYPE;
BEGIN
  PERFORM 1 FROM public.bot_users WHERE telegram_id=p_telegram_id FOR UPDATE;
  SELECT * INTO r FROM public.ai_request_reservations_v2 WHERE telegram_id=p_telegram_id AND request_key=p_request_key FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('status','missing'); END IF;
  IF r.state <> 'reserved' THEN RETURN jsonb_build_object('status',r.state); END IF;
  IF NOT p_delivered THEN
    UPDATE public.ai_daily_usage_v2 SET used_units=greatest(0,used_units-r.daily_units)
    WHERE telegram_id=p_telegram_id AND usage_day=r.usage_day;
    UPDATE public.bot_users SET bonus_requests=greatest(0,coalesce(bonus_requests,0))+r.bonus_units WHERE telegram_id=p_telegram_id;
  END IF;
  UPDATE public.ai_request_reservations_v2 SET state=CASE WHEN p_delivered THEN 'completed' ELSE 'refunded' END,settled_at=now()
    WHERE telegram_id=p_telegram_id AND request_key=p_request_key;
  RETURN jsonb_build_object('status',CASE WHEN p_delivered THEN 'completed' ELSE 'refunded' END);
END $$;

CREATE OR REPLACE FUNCTION public.ai_adjust_bonus_v2(p_telegram_id bigint,p_delta integer,p_set_zero boolean)
RETURNS integer LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE n integer;
BEGIN
  UPDATE public.bot_users SET bonus_requests=CASE WHEN p_set_zero THEN 0 ELSE greatest(0,coalesce(bonus_requests,0)+coalesce(p_delta,0)) END
  WHERE telegram_id=p_telegram_id RETURNING bonus_requests INTO n;
  RETURN coalesce(n,0);
END $$;

CREATE OR REPLACE FUNCTION public.ai_referral_v2(p_new_id bigint,p_referrer_id bigint,p_bonus integer)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE n integer;
BEGIN
  IF p_new_id=p_referrer_id OR p_bonus NOT BETWEEN 1 AND 20 THEN RETURN '{"awarded":false,"reason":"invalid"}'::jsonb; END IF;
  PERFORM telegram_id FROM public.bot_users WHERE telegram_id IN(p_new_id,p_referrer_id) ORDER BY telegram_id FOR UPDATE;
  IF (SELECT count(*) FROM public.bot_users WHERE telegram_id IN(p_new_id,p_referrer_id))<>2 THEN RETURN '{"awarded":false,"reason":"user_not_found"}'::jsonb; END IF;
  IF EXISTS(SELECT 1 FROM public.bot_users WHERE telegram_id=p_new_id AND referred_by IS NOT NULL) THEN RETURN '{"awarded":false,"reason":"already_referred"}'::jsonb; END IF;
  INSERT INTO public.referrals(referrer_id,referred_id,bonus_each) VALUES(p_referrer_id,p_new_id,p_bonus)
  ON CONFLICT(referred_id) DO NOTHING;
  IF NOT FOUND THEN RETURN '{"awarded":false,"reason":"already_referred"}'::jsonb; END IF;
  UPDATE public.bot_users SET bonus_requests=coalesce(bonus_requests,0)+p_bonus,referral_count=coalesce(referral_count,0)+1,
  referral_bonus_earned=coalesce(referral_bonus_earned,0)+p_bonus WHERE telegram_id=p_referrer_id RETURNING referral_count INTO n;
  UPDATE public.bot_users SET bonus_requests=coalesce(bonus_requests,0)+p_bonus,referred_by=p_referrer_id WHERE telegram_id=p_new_id;
  RETURN jsonb_build_object('awarded',true,'bonus_each',p_bonus,'referrer_id',p_referrer_id,'referrer_total_refs',n);
END $$;

-- This uses the existing 'payments' and 'bot_users' columns expected by the repository.
CREATE OR REPLACE FUNCTION public.ai_stars_apply_v2(p_telegram_id bigint,p_product text,p_stars integer,p_charge text)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE u public.bot_users%ROWTYPE; expiry timestamptz; b integer; expected integer; credited text;
BEGIN
  expected:=CASE p_product WHEN 'student' THEN 185 WHEN 'pro' THEN 380 WHEN 'pack_150' THEN 80 WHEN 'test_1star' THEN 1 ELSE 0 END;
  IF expected=0 OR p_stars IS DISTINCT FROM expected OR p_charge IS NULL OR length(p_charge) NOT BETWEEN 1 AND 512 THEN RAISE EXCEPTION 'Invalid Stars payment'; END IF;
  SELECT * INTO STRICT u FROM public.bot_users WHERE telegram_id=p_telegram_id FOR UPDATE;
  -- Do not replay a charge recorded before this migration (manual review if not credited).
  IF EXISTS(SELECT 1 FROM public.payments WHERE external_id IN('student:'||p_charge,'pro:'||p_charge,'pack_150:'||p_charge,'pack_100:'||p_charge,'test_1star:'||p_charge)) THEN
    RETURN jsonb_build_object('kind','duplicate');
  END IF;
  INSERT INTO public.ai_stars_receipts_v2(charge_id,telegram_id,product_key,stars)
  VALUES(p_charge,p_telegram_id,p_product,p_stars) ON CONFLICT(charge_id) DO NOTHING RETURNING charge_id INTO credited;
  IF credited IS NULL THEN RETURN jsonb_build_object('kind','duplicate'); END IF;
  IF p_product='student' THEN
    INSERT INTO public.payments(telegram_id,plan,amount,currency,provider,status,external_id,paid_at)
      VALUES(p_telegram_id,'student',p_stars,'XTR','telegram_stars','paid',p_product||':'||p_charge,now());
  ELSIF p_product='pro' THEN
    INSERT INTO public.payments(telegram_id,plan,amount,currency,provider,status,external_id,paid_at)
      VALUES(p_telegram_id,'pro',p_stars,'XTR','telegram_stars','paid',p_product||':'||p_charge,now());
  ELSE
    INSERT INTO public.payments(telegram_id,plan,amount,currency,provider,status,external_id,paid_at)
      VALUES(p_telegram_id,'pack_100',p_stars,'XTR','telegram_stars','paid',p_product||':'||p_charge,now());
  END IF;
  IF p_product IN('student','pro') THEN
    expiry:=CASE WHEN u.plan::text=p_product AND u.plan_expires_at::timestamptz>now() THEN u.plan_expires_at::timestamptz ELSE now() END+interval '30 days';
    IF p_product='student' THEN
      UPDATE public.bot_users SET plan='student',plan_expires_at=expiry WHERE telegram_id=p_telegram_id;
    ELSE
      UPDATE public.bot_users SET plan='pro',plan_expires_at=expiry WHERE telegram_id=p_telegram_id;
    END IF;
    RETURN jsonb_build_object('kind','plan','plan',p_product,'expires_at',(expiry AT TIME ZONE 'Asia/Tashkent')::date);
  END IF;
  b:=CASE p_product WHEN 'pack_150' THEN 150 ELSE 10 END;
  UPDATE public.bot_users SET bonus_requests=coalesce(bonus_requests,0)+b WHERE telegram_id=p_telegram_id RETURNING bonus_requests INTO b;
  RETURN jsonb_build_object('kind','bonus','added',CASE p_product WHEN 'pack_150' THEN 150 ELSE 10 END,'total_bonus',b);
END $$;

REVOKE ALL ON FUNCTION public.ai_quota_status_v2(bigint,bigint),public.ai_quota_reserve_v2(bigint,text,integer,bigint),public.ai_quota_finish_v2(bigint,text,boolean),public.ai_adjust_bonus_v2(bigint,integer,boolean),public.ai_referral_v2(bigint,bigint,integer),public.ai_stars_apply_v2(bigint,text,integer,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.ai_quota_status_v2(bigint,bigint),public.ai_quota_reserve_v2(bigint,text,integer,bigint),public.ai_quota_finish_v2(bigint,text,boolean),public.ai_adjust_bonus_v2(bigint,integer,boolean),public.ai_referral_v2(bigint,bigint,integer),public.ai_stars_apply_v2(bigint,text,integer,text) TO service_role;
COMMIT;
