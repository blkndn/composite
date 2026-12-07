create table orders (
  id bigint primary key,
  parent_id bigint references orders (id),
  customer_id bigint not null references customers (id) on delete cascade,
  agent_id bigint references customers (id) on update cascade on delete set null
);
create table order_lines (
  id bigint primary key,
  order_id bigint not null,
  constraint fk_order foreign key (order_id) references orders (id)
);
alter table customers add column order_id bigint references orders (id);
