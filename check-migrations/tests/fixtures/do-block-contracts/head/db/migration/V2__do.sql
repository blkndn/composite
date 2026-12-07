do $body$
begin
  alter table customers drop column name;
end
$body$;
