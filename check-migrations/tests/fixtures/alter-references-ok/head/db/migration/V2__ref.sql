alter table customers add constraint fk_agent foreign key (agent_id) references agents (id) on delete cascade;
alter table customers add column boss_id bigint references agents (id) on delete set null;
