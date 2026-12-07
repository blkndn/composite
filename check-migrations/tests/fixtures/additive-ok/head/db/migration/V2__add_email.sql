alter table customers add column email text;
create index customers_name_idx on customers (name);
