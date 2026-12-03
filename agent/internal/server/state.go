package server

import (
	"kvmconsole/agent/internal/journal"
	"kvmconsole/agent/internal/pb"
)

func state(s journal.State) pb.ExecState {
	switch s {
	case journal.Running:
		return pb.ExecState_EXEC_STATE_RUNNING
	case journal.Succeeded:
		return pb.ExecState_EXEC_STATE_SUCCEEDED
	case journal.Failed:
		return pb.ExecState_EXEC_STATE_FAILED
	case journal.Interrupted:
		return pb.ExecState_EXEC_STATE_INTERRUPTED
	}
	return pb.ExecState_EXEC_STATE_UNSPECIFIED
}
