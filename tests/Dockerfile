FROM node:22-bookworm-slim
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends openssh-server rsync python3 python3-venv procps fuse3 sshfs >/dev/null && mkdir -p /run/sshd && useradd -m -s /bin/bash dev && mkdir -p /home/dev/.ssh && chown -R dev:dev /home/dev && rm -f /etc/ssh/ssh_host_*
CMD ["bash","-c","ssh-keygen -A >/dev/null; exec /usr/sbin/sshd -D -e -o PasswordAuthentication=no"]
