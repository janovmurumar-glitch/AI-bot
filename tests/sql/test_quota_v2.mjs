import { PGlite } from '@electric-sql/pglite';
import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
const pg = new PGlite();
const run = (q, params=[]) => pg.query(q, params);
const scalar = async(q, params=[]) => (await run(q,params)).rows[0].value;
await pg.exec(`
CREATE ROLE anon;
CREATE ROLE authenticated;
CREATE ROLE service_role BYPASSRLS;
CREATE TABLE public.bot_users (
 telegram_id BIGINT PRIMARY KEY, plan text DEFAULT 'free', plan_expires_at timestamptz,
 role text DEFAULT 'user', bonus_requests integer DEFAULT 0,
 referred_by bigint, referral_count integer DEFAULT 0, referral_bonus_earned integer DEFAULT 0
);
CREATE TABLE public.stats_events (
 id bigserial PRIMARY KEY, telegram_id bigint, event_type text, created_at timestamptz DEFAULT now()
);
CREATE TABLE public.referrals (id bigserial PRIMARY KEY, referrer_id bigint, referred_id bigint UNIQUE, bonus_each integer);
CREATE TABLE public.payments (
 id bigserial PRIMARY KEY, telegram_id bigint, plan text, amount integer, currency text, provider text, status text, external_id text UNIQUE, paid_at timestamptz
);
GRANT ALL ON ALL TABLES IN SCHEMA public TO service_role;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO service_role;
INSERT INTO public.bot_users(telegram_id,role) VALUES(41,'user'),(42,'owner'),(43,'user'),(44,'user');
UPDATE public.bot_users SET bonus_requests=2 WHERE telegram_id=43;
`);
const sql = await readFile(process.argv[2] ?? new URL('../../migrations/ai_daily_quota_v2.sql', import.meta.url),'utf8');
await pg.exec(sql);
const reserve = (user,key,units) => scalar('select public.ai_quota_reserve_v2($1,$2,$3,42) AS value',[user,key,units]);
const settle = (user,key,delivered) => scalar('select public.ai_quota_finish_v2($1,$2,$3) AS value',[user,key,delivered]);
const status = (user) => scalar('select public.ai_quota_status_v2($1,42) AS value',[user]);
await pg.exec('SET ROLE service_role');
for(let i=0;i<10;i++) assert.equal((await reserve(41,'message:'+i,1)).status,'reserved');
assert.equal((await reserve(41,'message:10',1)).status,'denied');
assert.equal((await status(41)).remaining_24h,0);
assert.equal((await reserve(41,'message:0',1)).status,'duplicate');
assert.equal((await settle(41,'message:0',false)).status,'refunded');
assert.equal((await settle(41,'message:0',false)).status,'refunded');
assert.equal((await status(41)).remaining_24h,1);
assert.equal((await reserve(41,'message:11',1)).status,'reserved');
assert.equal((await settle(41,'message:11',true)).status,'completed');
assert.equal((await status(41)).remaining_24h,0);
assert.equal((await reserve(43,'combined',12)).status,'reserved');
assert.equal((await status(43)).bonus_requests,0);
assert.equal((await settle(43,'combined',false)).status,'refunded');
assert.equal((await status(43)).bonus_requests,2);
assert.equal((await status(43)).remaining_24h,10);
assert.equal((await reserve(42,'owner-multi',20)).status,'reserved');
assert.equal((await status(42)).is_unlimited,true);
const pay = () => scalar('select public.ai_stars_apply_v2(44,\'student\',185,\'receipt-a\') AS value');
assert.equal((await pay()).kind,'plan');
assert.equal((await pay()).kind,'duplicate');
assert.equal((await status(44)).plan,'student');
assert.equal(Number(await scalar('select count(*) AS value from payments')),1);
const p2 = () => scalar('select public.ai_stars_apply_v2(44,\'pack_150\',80,\'receipt-b\') AS value');
assert.equal((await p2()).kind,'bonus');
assert.equal((await p2()).kind,'duplicate');
assert.equal((await status(44)).bonus_requests,150);
const ref = () => scalar('select public.ai_referral_v2(43,41,5) AS value');
assert.equal((await ref()).awarded,true);
assert.equal((await ref()).awarded,false);
assert.equal((await status(43)).bonus_requests,7);
await pg.exec('RESET ROLE; SET ROLE anon');
await assert.rejects(()=>status(41),/permission denied/);
await pg.exec('RESET ROLE; SET ROLE authenticated');
await assert.rejects(()=>status(41),/permission denied/);
await pg.exec('RESET ROLE');
console.log('SQL checks passed: migration, cap/deny, duplicate/refund, bonuses, owner, Stars, referrals, denied client access.');
await pg.close();
