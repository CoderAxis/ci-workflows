// Package fixture is linted by scripts/test_go_lint_ratchet.py. A line that ends in `want:` must be
// found by exactly the checks it names, and every other line by none.
package fixture

import (
	"context"
	"database/sql"
	"net/http"
	"time"

	"github.com/jackc/pgx/v5"
)

type store struct{ db *sql.DB }

func (s *store) Save(ctx context.Context, id string) error {
	_, err := s.db.ExecContext(ctx, "UPDATE t SET saved = true WHERE id = $1", id)
	return err
}

func (s *store) Load(ctx context.Context, id string) (string, error) { return id, ctx.Err() }

func dropped(ctx context.Context, s *store) string {
	_ = s.Save(ctx, "a")     // want: errcheck
	s.Save(ctx, "b")         // want: errcheck
	v, _ := s.Load(ctx, "c") // want: errcheck
	defer s.Save(ctx, "d")   // want: errcheck
	return v
}

func notPassedOn(ctx context.Context, s *store) error {
	return s.Save(context.Background(), "a") // want: contextcheck
}

func leftOpen(ctx context.Context, c *http.Client) (int, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://example.com", nil)
	if err != nil {
		return 0, err
	}
	resp, err := c.Do(req) // want: bodyclose
	if err != nil {
		return 0, err
	}
	return resp.StatusCode, nil
}

func cannotBeStopped() (*http.Request, error) {
	return http.NewRequest(http.MethodGet, "http://example.com", nil) // want: noctx
}

func endedEarly(ctx context.Context, tx pgx.Tx) (n int, err error) {
	rows, err := tx.Query(ctx, "SELECT 1") // want: rowserrcheck
	if err != nil {
		return 0, err
	}
	defer rows.Close()
	for rows.Next() {
		n++
	}
	return n, nil
}

func rowsLeftOpen(ctx context.Context, db *sql.DB) error {
	rows, err := db.QueryContext(ctx, "SELECT 1") // want: sqlclosecheck
	if err != nil {
		return err
	}
	for rows.Next() {
	}
	return rows.Err()
}

func noHeaderTimeout(h http.Handler) *http.Server {
	return &http.Server{Addr: ":8080", Handler: h} // want: gosec G112
}

func noTimeouts(h http.Handler) error {
	return http.ListenAndServe(":8080", h) // want: gosec G114
}

func cancelLost(ctx context.Context) context.Context {
	ctx, _ = context.WithTimeout(ctx, time.Second) // want: govet lostcancel
	return ctx
}
