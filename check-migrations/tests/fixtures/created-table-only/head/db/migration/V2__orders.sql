create table orders (id bigint primary key, note text);
alter table orders alter column note type varchar(10);
alter table orders alter column note set not null;
alter table orders add column code text not null;
alter table orders rename column code to sku;
update orders set note = 1;
delete from orders;
truncate orders;
drop table orders;
