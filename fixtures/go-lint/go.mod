module example.com/go-lint-fixture

go 1.25

require github.com/jackc/pgx/v5 v5.0.0

// The two types the configuration names, so that this needs no network.
replace github.com/jackc/pgx/v5 => ./pgx
