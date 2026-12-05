
本项目提供了上传、下载、管理北航网盘文件的命令行工具，适合在无GUI的服务器上使用

# Anyshare API 参考 https://developers.aishutech.com/openDoc/product/2/version/3/doc/15

# 安装（建议在虚拟环境中）
pip install -e .

# 本机改造说明（adapt-network 分支）
# - TLS 使用 certifi 证书库（服务器 2025 年起换为 GlobalSign R46 证书链），可用 BHPAN_CA_BUNDLE 指定证书文件
# - 超时：BHPAN_CONNECT_TIMEOUT（默认 10 秒）、BHPAN_READ_TIMEOUT（默认 60 秒，指两次收到数据之间的最长间隔）
# - 上传超过分片大小的文件自动分片并发上传，每片校验 MD5，中断后重新执行同一命令会断点续传
#     bhpan upload big.tar home/temp --part-size 16 -j 4
# - 下载先写入 <文件名>.bhpan-part，断流自动重试，中断后重新执行同一命令会续传，完成后核对大小
# - 无人值守：设置 BHPAN_USERNAME、BHPAN_PASSWORD 环境变量即可登录（不写入配置文件）；
#   没有终端且缺少凭据时以退出码 2 结束而不是等待输入；命令失败时退出码为 1



# 第一次运行会提示登录
# 凭据存储路径   windows: AppData/Roaming/bhpan   linux: ~/.local/share/bhpan
# 存储的是用北航网盘提供的公钥加密的密码，如果不想存储登录凭据，每次手动输入，那么请在凭据存储路径下的config.json中把"store_password"改为false


# ls
bhpan ls [远程文件/文件夹]
#（可用home表示文档根目录）
bhpan ls home -h



# upload
bhpan upload [本地文件/文件夹] [远程文件夹]



# download
bhpan download [远程文件/文件夹] [本地文件夹]



# rm
bhpan rm [远程文件/文件夹]



# cat
bhpan cat [远程文件]
# 可pipe
bhpan cat home/xxx.txt | tail



# mv rm 和linux下类似
# 重命名
bhpan mv home/test.png home/test2.png
# 移动（home/dir2/dir3必须存在）
bhpan mv home/dir1/test.png home/dir2/dir3
# 移动并重命名
bhpan mv home/dir1/test.png home/dir2/dir3/test2.png
# -f 覆盖


# mkdir可直接创建多级路径
bhpan mkdir home/test/1/2/3



# link 外链分享

# 查看文件上的外链
bhpan link show [远程文件/文件夹]

# 开启/修改
# 启用密码 -p 
# 允许上传 --allow-upload 
# 禁止预览 --no-download
# --expires [过期天数]
bhpan link create [远程文件/文件夹]

# 停止分享
bhpan link delete [远程文件/文件夹]

