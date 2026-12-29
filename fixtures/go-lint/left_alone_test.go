package fixture

import (
	"context"
	"testing"
)

func TestDropsAnError(t *testing.T) { _ = (&store{}).Save(context.Background(), "a") }
