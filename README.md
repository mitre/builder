# Caldera Plugin: Builder

The Builder plugin enables Caldera to dynamically compile code segments into payloads that can be executed as abilities 
by implants.

### Installation:

Builder comes with Caldera and runs on a host with Docker. On Ubuntu or Kali (amd64), install the required docker components with the
following command in the folder of the plugin. It replaces the docker packages of the system, such as `docker.io`, with those of
download.docker.com, and writes the result of each step to `install_log.txt`: check that file afterwards. On other systems, install
Docker as described in the [Docker documentation](https://docs.docker.com/engine/install/).
```Bash
sudo ./install.sh
```

Then install the Python package in the Caldera directory:
```Bash
pip3 install -r plugins/builder/requirements.txt
```

Start Docker and stop Caldera. Add `- builder` to the `plugins` list in `conf/local.yml` (`conf/default.yml` before the first start and
with `--insecure`), and start Caldera again. The first start downloads the docker images of all environments in
`conf/environments.yml` (several gigabytes); the web interface answers after that.

### Dependencies/Requirements:
1. Docker, running, with access for the user who runs Caldera
2. Docker Python SDK (the package `docker`)
3. Internet access and several gigabytes of free disk space, for the docker images

### Sample Ability

The following ability will compile the HelloWorld.exe executable, copy it to the machine running the agent, and execute
it using either cmd or PowerShell.

```yaml
---

- id: 096a4e60-e761-4c16-891a-3dc4eff02e74
  name: C# Hello World
  description: Dynamically compile HelloWorld.exe
  tactic: execution
  technique:
    attack_id: T1059
    name: Command-Line Interface
  platforms:
    windows:
      psh,cmd:
        build_target: HelloWorld.exe
        language: csharp
        code: |
          using System;

          namespace HelloWorld
          {
              class Program
              {
                  static void Main(string[] args)
                  {
                      Console.WriteLine("Hello World!");
                  }
              }
          }
```

DLL dependencies can be added by declaring a `payloads` list beside `code`, for example `payloads: [name.dll]`. The files belong in the
`payloads` folder of an enabled plugin or in `data/payloads`.

### Names

`build_target` and the names of DLL files and Go modules consist of letters, digits and `.`, `_`, `-`, `+` or `@`, and begin with a
letter, a digit, `_` or one dot. `error.log` is reserved for the log of the build.

Give every ability a `build_target` of its own, and every system in it too. The shells of one entry, as `psh,cmd` above, share one.

The server log shows why an ability was left out of the build. An operation skips that ability and goes on; an ability with a `command`
of its own still runs that command alone.

### Changes

The plugin builds an ability when an operation uses it for the first time, and again after a change of its `code`, `language`,
`build_target`, `payloads` or environment. It replaces a program in `plugins/builder/payloads` that was changed by hand, for example
signed, with a new build.

* **Go modules**: after a build, `go_modules` in the `additional_info` of the ability holds their names. To use other modules, add all of
  them to `payloads`. To use none, empty `go_modules`.
* **API**: send the `additional_info` back when you change an ability through the API.
* **Languages**: start the server again after you add a language to `conf/environments.yml`.
* **Restarts**: to keep a build after a restart, use the ability in an operation and save it in the editor right after.
* **Updates**: add the Go modules to `payloads` again before you change a Go ability that was built with version 5.3.0 or earlier.

### Folders

The user who runs Caldera needs write access to `plugins/builder/build` and `plugins/builder/payloads`. The server log shows how to
repair the access.

The output of a build becomes a payload if the build command ends with exit code 0. The server log shows any other exit code.

Keep your own files outside of `plugins/builder/build`: the server removes the folders of earlier builds when it starts. Payloads are
regular files: the server removes links from `plugins/builder/payloads` when it starts, and its log shows where they led to.

[Read the full docs](https://caldera.readthedocs.io/en/latest/Dynamically-Compiled-Payloads.html)
