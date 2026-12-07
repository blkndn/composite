create table orders (id bigint primary key);
alter table orders add column customer_id bigint references customers (id) on delete restrict;
