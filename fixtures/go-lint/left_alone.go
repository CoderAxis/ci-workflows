package fixture

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"os"
	"time"

	"github.com/jackc/pgx/v5"
)

// Nothing here is found.
func leftAlone(ctx context.Context, tx pgx.Tx, w http.ResponseWriter, conn net.Conn, s *store) error {
	defer func() { _ = tx.Rollback(ctx) }()
	defer tx.Rollback(ctx)
	defer conn.Close()
	_ = os.Remove("scratch")
	_, _ = w.Write([]byte("ok"))
	fmt.Fprintln(w, "ok")
	_ = conn.SetReadDeadline(time.Now())
	_ = s.Save(ctx, "a") //nolint:errcheck // an example of saying why

	// CT-07: a write that outlives the request it belongs to keeps the request's values.
	recordCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Second)
	defer cancel()
	if err := s.Save(recordCtx, "b"); err != nil {
		return err
	}
	return tx.Commit(ctx)
}
