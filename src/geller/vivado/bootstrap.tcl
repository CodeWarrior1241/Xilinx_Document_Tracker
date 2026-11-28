# Geller session server: lets an outside process run Tcl in this Vivado (or tclsh, in tests).
#
# Launched:  vivado -mode tcl -source bootstrap.tcl -tclargs <session_dir>
#            serves until Vivado exits (vwait), so the session keeps its state between commands.
#            (vivado -mode gui ... -tclargs <session_dir> attach: as below, no vwait.)
# Attached:  set ::geller_attach_dir <session_dir>; source bootstrap.tcl
#            (pasted into an open Vivado's Tcl console; no vwait, the GUI's event loop serves).
#
# The session directory holds `token` (written by Geller, mode 0600). On start this script
# writes `ready`: "<port> <pid> <version> <pwd>". It listens on 127.0.0.1 only.
#
# One line each way:
#   request  <token> <RUN|PING|RESULT> <id> <flags> <hex utf-8 Tcl>      flags: "e" echo, "-" none
#   reply    <id> <rc> <ms> <hex utf-8 result> <hex utf-8 project directory>
# rc is Tcl's catch code (0 ok, 1 error), -1 for an unknown RESULT id, 3 for a refused request.

namespace eval ::geller {
    variable dir ""
    variable token ""
    variable order {}
    variable done
    array set done {}
}

proc ::geller::hex {s} { return [binary encode hex [encoding convertto utf-8 $s]] }
proc ::geller::unhex {h} { return [encoding convertfrom utf-8 [binary decode hex $h]] }

proc ::geller::project_dir {} {
    if {[catch {current_project -quiet} p] || $p eq ""} { return "" }
    if {[catch {get_property DIRECTORY $p} d]} { return "" }
    return $d
}

proc ::geller::remember {id reply} {
    variable done
    variable order
    set done($id) $reply
    lappend order $id
    if {[llength $order] > 50} {
        unset -nocomplain done([lindex $order 0])
        set order [lrange $order 1 end]
    }
}

proc ::geller::accept {ch addr port} {
    fconfigure $ch -buffering line -translation lf -encoding binary
    fileevent $ch readable [list ::geller::handle $ch]
}

proc ::geller::handle {ch} {
    if {[catch {gets $ch line} n] || $n < 0} {
        catch {close $ch}
        return
    }
    lassign [split [string trim $line] " "] tok kind id flags payload
    if {$tok ne $::geller::token} {
        catch {puts $ch "$id 3 0 [hex {refused: bad token}] "; close $ch}
        return
    }
    switch -- $kind {
        PING {
            set reply "$id 0 0 [hex pong] [hex [project_dir]]"
        }
        RESULT {
            if {[info exists ::geller::done($id)]} {
                set reply $::geller::done($id)
            } else {
                set reply "$id -1 0 [hex {unknown request id}] "
            }
        }
        RUN {
            set cmd [unhex $payload]
            if {$flags eq "e"} {
                set first [lindex [split $cmd "\n"] 0]
                puts "geller\[$id\]> $first"
            }
            set t0 [clock milliseconds]
            set rc [catch {uplevel #0 $cmd} res]
            set ms [expr {[clock milliseconds] - $t0}]
            set reply "$id $rc $ms [hex $res] [hex [project_dir]]"
            remember $id $reply
        }
        default {
            set reply "$id 3 0 [hex "refused: unknown request $kind"] "
        }
    }
    # The client may have given up waiting (timeout); the result stays available through RESULT.
    catch {puts $ch $reply; flush $ch}
}

proc ::geller::start {dir mode} {
    variable token
    set ::geller::dir $dir
    set f [open [file join $dir token] r]
    set token [string trim [read $f]]
    close $f
    set s [socket -server ::geller::accept -myaddr 127.0.0.1 0]
    set port [lindex [fconfigure $s -sockname] 2]
    set ver tclsh
    catch {set ver [version -short]}
    set tmp [file join $dir ready.tmp]
    set f [open $tmp w]
    puts $f "$port [pid] $ver [pwd]"
    close $f
    file rename -force $tmp [file join $dir ready]
    puts "geller: session server listening on 127.0.0.1:$port"
    if {$mode eq "serve"} {
        vwait ::geller::forever
    }
}

if {[info exists ::geller_attach_dir]} {
    ::geller::start $::geller_attach_dir attach
} elseif {[info exists ::argv] && [llength $::argv] >= 1} {
    # "-tclargs <dir> attach" is used for a GUI launch: the GUI's event loop serves the socket.
    ::geller::start [lindex $::argv 0] [expr {[lindex $::argv 1] eq "attach" ? "attach" : "serve"}]
}
